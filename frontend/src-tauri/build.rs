use std::{env, ffi::OsStr, fs, path::PathBuf};

// Only the small digest table goes into the shell. The package copies these same source
// trees byte-for-byte, so the table follows the actual checkout's line endings and assets.
fn write_avatar_seed_digests() {
    use sha2::{Digest, Sha256};
    use std::{collections::BTreeMap, fmt::Write, path::Path};

    fn visit(dir: &Path, prefix: &str, files: &mut BTreeMap<String, (usize, String)>) {
        for entry in fs::read_dir(dir).expect("read builtin avatar seeds") {
            let entry = entry.expect("read avatar seed entry");
            let path = entry.path();
            let name = entry
                .file_name()
                .into_string()
                .expect("UTF-8 avatar seed name");
            let relative = format!("{prefix}/{name}");
            let kind = entry.file_type().expect("read avatar seed type");
            if kind.is_dir() {
                visit(&path, &relative, files);
            } else {
                assert!(kind.is_file(), "unexpected avatar seed type at {path:?}");
                let bytes = fs::read(path).expect("read avatar seed bytes");
                files.insert(
                    relative,
                    (bytes.len(), format!("{:x}", Sha256::digest(&bytes))),
                );
            }
        }
    }
    let mut files = BTreeMap::new();
    for (dir, prefix) in [
        ("../public/live2d-models/hiyori", "live2d/hiyori"),
        ("../public/spine-models/ark-models", "spine/ark-models"),
    ] {
        println!("cargo:rerun-if-changed={dir}");
        visit(Path::new(dir), prefix, &mut files);
    }
    assert!(!files.is_empty(), "builtin avatar seeds unavailable");
    let mut table = String::from("&[\n");
    for (path, (size, hash)) in files {
        writeln!(table, "({path:?}, {size}, {hash:?}),").unwrap();
    }
    table.push_str("]\n");
    let output = PathBuf::from(env::var_os("OUT_DIR").unwrap()).join("avatar-seed-digests.rs");
    fs::write(output, table).expect("write avatar seed digests");
}

fn write_workspace_maintenance_image(helper_only: bool) {
    let output = PathBuf::from(env::var_os("OUT_DIR").expect("Cargo OUT_DIR"))
        .join("workspace-maintenance.bin");
    let src = env::var_os("AGENT_FRIEND_WORKSPACE_MAINTENANCE_HELPER_PATH");
    let packaged = env::var_os("AGENT_FRIEND_BUILD_IDENTITY_JSON").is_some()
        && env::var_os("AGENT_FRIEND_INSTALL_PROFILE_JSON").is_some();
    if !helper_only && packaged && env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("windows") {
        if let Some(path) = src.map(PathBuf::from) {
            assert!(
                path.is_absolute()
                    && path.file_name()
                        == Some(OsStr::new("agent-friend-workspace-maintenance.exe")),
                "workspace maintenance embedding requires a qualified package input"
            );
            println!("cargo:rerun-if-changed={}", path.display());
            let image = fs::read(path).expect("read qualified workspace maintenance image");
            assert!(
                !image.is_empty(),
                "empty qualified workspace maintenance image"
            );
            fs::write(output, image).expect("embed qualified workspace maintenance image");
            println!("cargo:rustc-cfg=workspace_maintenance_embedded");
            return;
        }
    }
    // Overwrite a previous invocation's image if Cargo reuses this OUT_DIR.
    fs::write(output, []).expect("clear unavailable workspace maintenance image");
}

fn main() {
    write_avatar_seed_digests();
    println!("cargo:rustc-check-cfg=cfg(workspace_maintenance_embedded)");
    println!("cargo:rerun-if-env-changed=AGENT_FRIEND_WORKSPACE_MAINTENANCE_ONLY");
    println!("cargo:rerun-if-env-changed=AGENT_FRIEND_WORKSPACE_MAINTENANCE_HELPER_PATH");
    println!("cargo:rerun-if-env-changed=AGENT_FRIEND_BUILD_IDENTITY_JSON");
    println!("cargo:rerun-if-env-changed=AGENT_FRIEND_INSTALL_PROFILE_JSON");
    println!("cargo:rerun-if-env-changed=AGENT_FRIEND_UPDATE_PUBLIC_KEY");
    if let Some(key) = env::var_os("AGENT_FRIEND_UPDATE_PUBLIC_KEY") {
        let key = key.to_str().expect("update public key must be UTF-8");
        assert!(
            !key.is_empty()
                && key.len() <= 8192
                && key
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b"+/=".contains(&c)),
            "AGENT_FRIEND_UPDATE_PUBLIC_KEY must be a single line of Tauri Base64"
        );
    }
    println!("cargo:rerun-if-env-changed=AGENT_FRIEND_PRODUCT_VERSION");
    let product_version = std::env::var("AGENT_FRIEND_PRODUCT_VERSION")
        .unwrap_or_else(|_| env!("CARGO_PKG_VERSION").to_string());
    assert!(
        !product_version.contains('\r') && !product_version.contains('\n'),
        "AGENT_FRIEND_PRODUCT_VERSION must be a single line"
    );
    println!("cargo:rustc-env=AGENT_FRIEND_PRODUCT_VERSION={product_version}");
    let helper_only =
        env::var_os("AGENT_FRIEND_WORKSPACE_MAINTENANCE_ONLY").as_deref() == Some(OsStr::new("1"));
    write_workspace_maintenance_image(helper_only);
    if helper_only {
        // Keep Tauri codegen for the same-package library, without the GUI's
        // Common Controls side-by-side dependency in the maintenance binary.
        let attributes = tauri_build::Attributes::new()
            .windows_attributes(tauri_build::WindowsAttributes::new_without_app_manifest());
        tauri_build::try_build(attributes).expect("build maintenance target resources");
    } else {
        tauri_build::build()
    }
}
