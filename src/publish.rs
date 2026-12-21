use crate::host::{self, Config};
use anyhow::{bail, ensure, Context, Result};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::{self, File, OpenOptions},
    io::Read,
    os::unix::{
        fs::{MetadataExt, PermissionsExt},
        io::AsRawFd,
    },
    path::{Path, PathBuf},
};

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct Entry {
    kind: String,
    mode: u32,
    value: String,
}
type Tree = BTreeMap<PathBuf, Entry>;
#[derive(Clone, Serialize, Deserialize)]
pub struct Edit {
    pub path: PathBuf,
    old: Option<Entry>,
    new: Option<Entry>,
}
fn entry(p: &Path) -> Result<Option<Entry>> {
    let m = match fs::symlink_metadata(p) {
        Ok(m) => m,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(e.into()),
    };
    let (kind, value) = if m.is_file() {
        let mut hash = Sha256::new();
        std::io::copy(&mut File::open(p)?, &mut hash)?;
        ("file", format!("{:x}", hash.finalize()))
    } else if m.is_dir() {
        ensure!(
            m.ino() != 2,
            "nested Btrfs subvolume omitted at {}",
            p.display()
        );
        ("dir", String::new())
    } else if m.is_symlink() {
        (
            "link",
            fs::read_link(p)?
                .to_str()
                .context("non-UTF8 link")?
                .to_owned(),
        )
    } else {
        bail!("unsupported special file: {}", p.display())
    };
    Ok(Some(Entry {
        kind: kind.into(),
        mode: m.mode() & 0o7777,
        value,
    }))
}
fn scan(root: &Path, names: &[String]) -> Result<Tree> {
    let mut tree = Tree::new();
    let mut todo: Vec<PathBuf> = names.iter().map(PathBuf::from).collect();
    while let Some(rel) = todo.pop() {
        ensure!(rel.to_str().is_some(), "non-UTF8 publish path");
        ensure!(tree.len() < 200000, "publish scope exceeds 200000 entries");
        let full = root.join(&rel);
        if let Some(e) = entry(&full)? {
            if e.kind == "dir" {
                for child in fs::read_dir(full)? {
                    todo.push(rel.join(child?.file_name()));
                }
            }
            tree.insert(rel, e);
        }
    }
    Ok(tree)
}
pub fn edits(c: &Config, base: &Path, view: &Path) -> Result<Vec<Edit>> {
    let before = scan(base, &c.publish)?;
    let after = scan(view, &c.publish)?;
    let keys: BTreeSet<_> = before.keys().chain(after.keys()).collect();
    let mut result = Vec::new();
    for k in keys {
        if before.get(k) != after.get(k) {
            ensure!(result.len() < 10000, "more than 10000 changed paths");
            result.push(Edit {
                path: k.clone(),
                old: before.get(k).cloned(),
                new: after.get(k).cloned(),
            });
        }
    }
    Ok(result)
}
fn preview(p: &Path, e: &Option<Entry>) -> Result<Option<String>> {
    match e {
        None => Ok(Some(String::new())),
        Some(e) if e.kind == "file" => {
            let mut bytes = Vec::new();
            File::open(p)?.take(32769).read_to_end(&mut bytes)?;
            if bytes.len() > 32768 || bytes.contains(&0) {
                return Ok(None);
            }
            Ok(String::from_utf8(bytes).ok())
        }
        _ => Ok(None),
    }
}
pub fn report(c: &Config, base: &Path, view: &Path) -> Result<serde_json::Value> {
    let edits = edits(c, base, view)?;
    let mut diff = String::new();
    let mut truncated = false;
    for e in &edits {
        if diff.len() >= 65536 {
            truncated = true;
            break;
        }
        let rel = e.path.display();
        let a = preview(&base.join(&e.path), &e.old)?;
        let b = preview(&view.join(&e.path), &e.new)?;
        if let (Some(a), Some(b)) = (a, b) {
            let patch = similar::TextDiff::configure()
                .timeout(std::time::Duration::from_millis(75))
                .diff_lines(&a, &b)
                .unified_diff()
                .header(&format!("a/{rel}"), &format!("b/{rel}"))
                .to_string();
            if diff.len() + patch.len() > 65536 {
                truncated = true;
                break;
            }
            diff.push_str(&patch);
        } else {
            diff.push_str(&format!("{rel}: see path manifest\n"));
        }
    }
    Ok(
        serde_json::json!({"total_changes":edits.len(),"paths":edits.iter().take(256).collect::<Vec<_>>(),"paths_truncated":edits.len()>256,"diff":diff,"diff_truncated":truncated}),
    )
}
// All writers of the original must honor the project lock during publication.
// A missing ancestor is valid before creation or after a committed removal.
fn parents(root: &Path, rel: &Path) -> Result<()> {
    let mut current = root.to_path_buf();
    for x in rel.parent().unwrap().components() {
        current.push(x);
        match fs::symlink_metadata(&current) {
            Ok(m) => ensure!(m.is_dir(), "conflict: unsafe parent {}", current.display()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => break,
            Err(e) => return Err(e.into()),
        }
    }
    Ok(())
}
fn safe_metadata(p: &Path, e: &Entry) -> Result<()> {
    let m = fs::symlink_metadata(p)?;
    ensure!(
        m.uid() == host::uid() && m.gid() == unsafe { libc::getegid() } && e.mode & 0o7000 == 0,
        "unsupported ownership or special permission bits: {}",
        p.display()
    );
    if e.kind == "file" {
        ensure!(m.nlink() == 1, "hardlinked publish file: {}", p.display());
    }
    let name = std::ffi::CString::new(p.as_os_str().as_encoded_bytes())?;
    let size = unsafe { libc::llistxattr(name.as_ptr(), std::ptr::null_mut(), 0) };
    ensure!(
        size == 0,
        "extended attributes or unavailable xattr check: {}",
        p.display()
    );
    Ok(())
}
pub fn preflight(c: &Config, base: &Path, view: &Path, edits: &[Edit]) -> Result<()> {
    ensure!(
        scan(&c.project, &c.publish)? == scan(base, &c.publish)?,
        "conflict: original publish roots changed since snapshot"
    );
    for e in edits {
        for (entry, root) in [(&e.old, c.project.as_path()), (&e.new, view)] {
            if let Some(v) = entry {
                ensure!(
                    v.kind != "link",
                    "publication of symlink changes is unsupported: {}",
                    e.path.display()
                );
                safe_metadata(&root.join(&e.path), v)?;
                if v.kind == "dir" {
                    ensure!(
                        v.mode & 0o700 == 0o700,
                        "changed directory needs owner rwx: {}",
                        e.path.display()
                    );
                }
            }
        }
        if let (Some(a), Some(b)) = (&e.old, &e.new) {
            ensure!(
                a.kind == b.kind,
                "file/directory replacement needs separate selection"
            );
        }
        if let Some(parent) = e.path.parent() {
            let mut p = c.project.join(parent);
            while !p.exists() {
                p.pop();
            }
            ensure!(
                fs::metadata(p)?.mode() & 0o300 == 0o300,
                "publish parent is read-only"
            );
        }
    }
    Ok(())
}
fn install_file(src: &Path, dst: &Path, tmp: &Path, mode: u32) -> Result<()> {
    let from = File::open(src)?;
    let file = OpenOptions::new().write(true).create_new(true).open(tmp)?;
    if unsafe { libc::ioctl(file.as_raw_fd(), 0x40049409u32 as _, from.as_raw_fd()) } != 0 {
        return Err(std::io::Error::last_os_error()).context("reflink publish file");
    }
    file.set_permissions(fs::Permissions::from_mode(mode))?;
    file.sync_all()?;
    fs::rename(tmp, dst)?;
    Ok(())
}
pub fn apply(c: &Config, view: &Path, edits: &[Edit], stage: &Path) -> Result<()> {
    let mut ordered: Vec<_> = edits.iter().collect();
    ordered.sort_by_key(|e| {
        let depth = e.path.components().count();
        if e.new.is_none() {
            (2, usize::MAX - depth)
        } else if e.new.as_ref().is_some_and(|new| new.kind == "dir") {
            (0, depth)
        } else {
            (1, depth)
        }
    });
    if !stage.exists() {
        host::private_dir(stage)?;
    }
    let m = fs::symlink_metadata(stage)?;
    ensure!(
        m.is_dir() && m.uid() == host::uid() && m.mode() & 0o077 == 0,
        "unsafe staging directory"
    );
    let tmp = stage.join("file");
    for e in ordered {
        parents(&c.project, &e.path)?;
        let dst = c.project.join(&e.path);
        let current = entry(&dst)?;
        if current == e.new {
            continue;
        }
        ensure!(
            current == e.old,
            "recovery conflict at {}",
            e.path.display()
        );
        if let Some(v) = &current {
            safe_metadata(&dst, v)?;
        }
        match &e.new {
            Some(n) if n.kind == "dir" => {
                if current.is_none() {
                    let dir = stage.join("dir");
                    if dir.exists() {
                        fs::remove_dir(&dir)?;
                    }
                    fs::create_dir(&dir)?;
                    fs::set_permissions(&dir, fs::Permissions::from_mode(n.mode))?;
                    host::sync_dir(&dir)?;
                    fs::rename(&dir, &dst)?;
                }
                fs::set_permissions(&dst, fs::Permissions::from_mode(n.mode))?;
                host::sync_dir(&dst)?;
            }
            Some(n) => {
                if tmp.exists() {
                    fs::remove_file(&tmp)?;
                }
                install_file(&view.join(&e.path), &dst, &tmp, n.mode)?;
            }
            None if current.as_ref().unwrap().kind == "dir" => fs::remove_dir(&dst)?,
            None => fs::remove_file(&dst)?,
        }
        host::sync_dir(dst.parent().unwrap())?;
    }
    if tmp.exists() {
        fs::remove_file(tmp)?;
    }
    fs::remove_dir(stage)?;
    host::sync_fs(&c.project)
}
