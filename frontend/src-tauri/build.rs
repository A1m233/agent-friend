use std::{env, ffi::OsStr, fs, path::PathBuf};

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
    println!("cargo:rustc-check-cfg=cfg(workspace_maintenance_embedded)");
    println!("cargo:rerun-if-env-changed=AGENT_FRIEND_WORKSPACE_MAINTENANCE_ONLY");
    println!("cargo:rerun-if-env-changed=AGENT_FRIEND_WORKSPACE_MAINTENANCE_HELPER_PATH");
    println!("cargo:rerun-if-env-changed=AGENT_FRIEND_BUILD_IDENTITY_JSON");
    println!("cargo:rerun-if-env-changed=AGENT_FRIEND_INSTALL_PROFILE_JSON");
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
