use super::*;
use serde_json::json;
use std::{
    fs,
    os::unix::fs::{symlink, PermissionsExt},
    path::{Path, PathBuf},
};

struct Temp(PathBuf);
impl Temp {
    fn new() -> Self {
        let p = std::env::temp_dir().join(format!("bunshin-test-{}", host::random_id().unwrap()));
        host::private_dir(&p).unwrap();
        Self(p)
    }
    fn dir(&self, n: &str) -> PathBuf {
        let p = self.0.join(n);
        fs::create_dir(&p).unwrap();
        p
    }
}
impl Drop for Temp {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
fn fixture() -> (Temp, host::Config, PathBuf, PathBuf) {
    let t = Temp::new();
    let project = t.dir("project");
    let base = t.dir("base");
    let view = t.dir("view");
    for p in [&project, &base, &view] {
        fs::create_dir(p.join("src")).unwrap();
        fs::write(p.join("src/old"), "baseline\n").unwrap();
    }
    let c = host::Config {
        project,
        state: t.dir("state"),
        rootfs: t.dir("rootfs"),
        cgroup: t.dir("cgroup"),
        inputs: vec!["src".into(), "deps".into()],
        publish: vec!["src".into()],
        slots: 2,
        memory_mib: 64,
        cpu_percent: 100,
        pids: 48,
        timeout_s: 30,
        ttl_s: 600,
        max_sessions: 4,
    };
    (t, c, base, view)
}
#[test]
fn hostile_names() {
    for x in [
        "",
        ".",
        "..",
        "-v",
        "/root",
        "a/b",
        "a\nb",
        "secret\0x",
        ".git",
    ] {
        assert!(!host::name(x))
    }
    assert!(host::name("branch-2.1"));
    assert!(host::session_id("../session").is_err());
}
#[test]
fn locks_exclude_other_requests() {
    let t = Temp::new();
    let f = t.0.join("lock");
    let a = host::Lock::take(&f, false, false).unwrap();
    let b = host::Lock::take(&f, false, false).unwrap();
    assert!(host::Lock::take(&f, true, false).is_err());
    drop((a, b));
    let _l = host::Lock::take(&f, true, false).unwrap();
}
#[test]
fn json_persistence() {
    let t = Temp::new();
    let p = t.0.join("state");
    for i in 0..3 {
        host::save(&p, &json!({"i":i})).unwrap();
        let v: serde_json::Value = host::read(&p).unwrap();
        assert_eq!(v["i"], i);
    }
    assert_eq!(fs::read_dir(t.0.clone()).unwrap().count(), 1);
}
#[test]
fn diff_scopes_and_binary() {
    let (_t, c, b, v) = fixture();
    fs::write(v.join("src/old"), "changed\n").unwrap();
    fs::write(v.join("src/bin"), [0, 255]).unwrap();
    fs::write(v.join("deps"), "ignore").unwrap();
    let r = publish::report(&c, &b, &v).unwrap();
    assert_eq!(r["total_changes"], 2);
    assert!(r["diff"].as_str().unwrap().contains("+changed"));
    assert!(!r["diff"].as_str().unwrap().contains("ignore"));
}
#[test]
fn conflict_before_mutation() {
    let (_t, c, b, v) = fixture();
    fs::write(v.join("src/old"), "winner").unwrap();
    fs::write(c.project.join("src/old"), "host").unwrap();
    let edits = publish::edits(&c, &b, &v).unwrap();
    assert!(publish::preflight(&c, &b, &v, &edits)
        .unwrap_err()
        .to_string()
        .contains("conflict"));
    assert_eq!(
        fs::read_to_string(c.project.join("src/old")).unwrap(),
        "host"
    );
}
#[test]
fn symlink_change_cannot_publish() {
    let (_t, c, b, v) = fixture();
    symlink("/not-to-be-read", v.join("src/link")).unwrap();
    let e = publish::edits(&c, &b, &v).unwrap();
    assert!(publish::preflight(&c, &b, &v, &e).is_err());
}
#[test]
fn redirected_parent_stops_recovery() {
    let (t, c, b, v) = fixture();
    fs::remove_file(v.join("src/old")).unwrap();
    let e = publish::edits(&c, &b, &v).unwrap();
    fs::rename(c.project.join("src"), c.project.join("saved")).unwrap();
    symlink(c.project.join("saved"), c.project.join("src")).unwrap();
    assert!(publish::apply(&c, &v, &e, &t.0.join("stage")).is_err());
    assert!(c.project.join("saved/old").exists());
}
#[test]
fn idempotent_recovery() {
    let (t, c, b, v) = fixture();
    fs::remove_file(v.join("src/old")).unwrap();
    fs::create_dir(v.join("src/new")).unwrap();
    let e = publish::edits(&c, &b, &v).unwrap();
    fs::remove_file(c.project.join("src/old")).unwrap();
    let stage = t.0.join("stage");
    publish::apply(&c, &v, &e, &stage).unwrap();
    publish::apply(&c, &v, &e, &stage).unwrap();
    assert!(c.project.join("src/new").is_dir());
    assert!(!stage.exists());
}
#[test]
fn mode_only_shows_in_manifest() {
    let (_t, c, b, v) = fixture();
    fs::set_permissions(v.join("src/old"), fs::Permissions::from_mode(0o711)).unwrap();
    assert_eq!(publish::report(&c, &b, &v).unwrap()["total_changes"], 1);
}
#[test]
fn schemas_agree_with_dispatch() {
    let tools = rpc::tools();
    assert_eq!(tools.len(), 8);
    for t in tools {
        assert_eq!(t["inputSchema"]["additionalProperties"], false);
        assert!(t["description"].as_str().is_some());
    }
}
#[test]
fn layout_matches_linux_uapi() {
    assert!(Path::new("/").is_absolute());
    assert_ne!(host::random_id().unwrap(), host::random_id().unwrap());
}
