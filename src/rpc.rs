use crate::{
    engine::{self, Args},
    host::Config,
};
use anyhow::{Context, Result};
use serde_json::{json, Map, Value};
use std::{
    collections::HashMap,
    io::{BufRead, BufReader, Read, Write},
    sync::{
        atomic::{AtomicBool, AtomicUsize, Ordering},
        Arc, Mutex,
    },
    thread,
};

pub fn tools() -> Vec<Value> {
    let mut out = Vec::new();
    for (name,description,fields,optional) in [
        ("snapshot","Freeze the configured project and fork 2–16 named branches.","branches",""),
        ("run","Execute argv in one branch and return its exit status, logs and cgroup metrics. Busy requests can be retried.","session branch argv","timeout_s"),
        ("status","List session branches and active run IDs.","session",""),
        ("cancel","Request cancellation of the active command on a branch.","session branch",""),
        ("report","Return recent runs, a path manifest and a bounded unified diff for publication roots.","session branch",""),
        ("select","Publish the named winner and destroy all session branches. This changes the original project.","session branch",""),
        ("discard","Destroy an idle session and all its branches.","session",""),
        ("gc","Recover journaled selections and remove expired or incomplete sessions.","",""),
    ]{
        let mut props=Map::new();
        for f in fields.split_whitespace().chain(optional.split_whitespace()){
            props.insert(f.into(),match f{"argv"|"branches"=>json!({"type":"array","items":{"type":"string"}}),"timeout_s"=>json!({"type":"integer","minimum":1}),_=>json!({"type":"string"})});
        }
        out.push(json!({"name":name,"description":description,"inputSchema":{"type":"object","properties":props,"required":fields.split_whitespace().collect::<Vec<_>>(),"additionalProperties":false}}));
    }
    out
}
fn send<W: Write>(out: &Mutex<W>, id: &Value, result: Value) -> Result<()> {
    let mut value = json!({"jsonrpc":"2.0","id":id});
    value
        .as_object_mut()
        .unwrap()
        .extend(result.as_object().unwrap().clone());
    let mut out = out.lock().unwrap();
    serde_json::to_writer(&mut *out, &value)?;
    out.write_all(b"\n")?;
    out.flush()?;
    Ok(())
}
fn err(code: i32, message: &str) -> Value {
    json!({"error":{"code":code,"message":message}})
}
pub struct Server {
    pub config: Config,
    pub inflight: AtomicUsize,
}
impl Server {
    pub fn new(config: Config) -> Self {
        Self {
            config,
            inflight: AtomicUsize::new(0),
        }
    }
}
type CancelMap = Arc<Mutex<HashMap<String, Arc<AtomicBool>>>>;
struct Connection(CancelMap);
impl Drop for Connection {
    fn drop(&mut self) {
        for c in self.0.lock().unwrap().values() {
            c.store(true, Ordering::Relaxed);
        }
    }
}
pub fn serve<R: Read, W: Write + Send + 'static>(
    server: Arc<Server>,
    input: R,
    output: W,
) -> Result<()> {
    let out = Arc::new(Mutex::new(output));
    let mut input = BufReader::new(input);
    let jobs: CancelMap = Arc::default();
    let _end = Connection(jobs.clone());
    let mut initialized = false;
    loop {
        let mut line = Vec::new();
        if input.by_ref().take(262145).read_until(b'\n', &mut line)? == 0 {
            break;
        }
        if line.len() > 262144 {
            send(&out, &Value::Null, err(-32600, "frame too large"))?;
            break;
        }
        let v: Value = match serde_json::from_slice(&line) {
            Ok(v) => v,
            Err(_) => {
                send(&out, &Value::Null, err(-32700, "invalid JSON"))?;
                continue;
            }
        };
        let id = &v["id"];
        let method = v["method"].as_str().unwrap_or("");
        let p = &v["params"];
        if v["jsonrpc"] != "2.0" || method.is_empty() {
            send(&out, id, err(-32600, "invalid request"))?;
            continue;
        }
        if id.is_null() {
            if method == "notifications/cancelled" {
                if let Some(flag) = jobs.lock().unwrap().get(&p["requestId"].to_string()) {
                    flag.store(true, Ordering::Relaxed);
                }
            }
            continue;
        }
        let response = match method {
            "initialize" => {
                initialized = true;
                let requested = p["protocolVersion"].as_str().unwrap_or("");
                let version = match requested {
                    "2025-11-25" | "2025-06-18" | "2025-03-26" | "2024-11-05" => requested,
                    _ => "2025-06-18",
                };
                json!({"result":{"protocolVersion":version,"capabilities":{"tools":{}},"serverInfo":{"name":"bunshin","version":env!("CARGO_PKG_VERSION")}}})
            }
            "ping" => json!({"result":{}}),
            _ if !initialized => err(-32002, "initialize first"),
            "tools/list" => json!({"result":{"tools":tools()}}),
            "tools/call" => {
                let name = p["name"].as_str().unwrap_or("");
                let args = p.get("arguments").cloned().unwrap_or(json!({}));
                let schemas = tools();
                let Some(tool) = schemas.iter().find(|t| t["name"] == name) else {
                    send(&out, id, err(-32602, "unknown tool"))?;
                    continue;
                };
                let schema = &tool["inputSchema"];
                let valid = args.as_object().is_some_and(|m| {
                    m.keys().all(|k| schema["properties"].get(k).is_some())
                        && schema["required"]
                            .as_array()
                            .unwrap()
                            .iter()
                            .all(|k| m.contains_key(k.as_str().unwrap()))
                });
                let args = serde_json::from_value::<Args>(args);
                if !valid || args.is_err() {
                    send(&out, id, err(-32602, "invalid tool arguments"))?;
                    continue;
                }
                let flag = Arc::new(AtomicBool::new(false));
                if jobs.lock().unwrap().contains_key(&id.to_string()) {
                    send(&out, id, err(-32600, "duplicate active request id"))?;
                    continue;
                }
                if server.inflight.fetch_add(1, Ordering::Relaxed) >= server.config.slots + 16 {
                    server.inflight.fetch_sub(1, Ordering::Relaxed);
                    send(&out, id, err(-32000, "worker busy"))?;
                    continue;
                }
                jobs.lock().unwrap().insert(id.to_string(), flag.clone());
                let server = server.clone();
                let jobs = jobs.clone();
                let out = out.clone();
                let id = id.clone();
                let name = name.to_owned();
                let args = args?;
                thread::spawn(move || {
                    let result = engine::call(&server.config, &name, args, &flag);
                    let (bad, msg) = match result {
                        Ok(v) => (false, v.to_string()),
                        Err(e) => (true, format!("{e:#}")),
                    };
                    let _ = send(
                        &out,
                        &id,
                        json!({"result":{"isError":bad,"content":[{"type":"text","text":msg}]}}),
                    );
                    jobs.lock().unwrap().remove(&id.to_string());
                    server.inflight.fetch_sub(1, Ordering::Relaxed);
                });
                continue;
            }
            _ => err(-32601, "unknown method"),
        };
        send(&out, id, response).context("write MCP frame")?;
    }
    Ok(())
}
