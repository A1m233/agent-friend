//! Loader policy for short-lived native maintenance processes. The desktop UI
//! has its own input methods and never calls this initializer.
use std::{ffi::c_void, mem::size_of};
use windows::Win32::System::Threading::{
    GetCurrentProcess, GetProcessMitigationPolicy, ProcessExtensionPointDisablePolicy,
    ProcessSignaturePolicy, SetProcessMitigationPolicy, PROCESS_MITIGATION_POLICY,
};

#[derive(Debug)]
pub(crate) struct LoaderError {
    pub(crate) code: &'static str,
    pub(crate) winerror: Option<u32>,
}

fn require_bit(
    policy: PROCESS_MITIGATION_POLICY,
    unavailable: &'static str,
    unverified: &'static str,
) -> Result<(), LoaderError> {
    let native_error = |e: windows::core::Error| LoaderError {
        code: unavailable,
        winerror: Some(e.code().0 as u32 & 0xffff),
    };
    let flags = || {
        let mut value = 0u32;
        unsafe {
            GetProcessMitigationPolicy(
                GetCurrentProcess(),
                policy,
                std::ptr::from_mut(&mut value).cast::<c_void>(),
                size_of::<u32>(),
            )
        }
        .map_err(native_error)?;
        Ok::<u32, LoaderError>(value)
    };
    let current = flags()?;
    if current & 1 == 0 {
        let required = current | 1;
        unsafe {
            SetProcessMitigationPolicy(
                policy,
                std::ptr::from_ref(&required).cast::<c_void>(),
                size_of::<u32>(),
            )
        }
        .map_err(native_error)?;
    }
    let enforced = flags()?;
    // Windows can report additional effective policy bits. The explicit
    // enforcement bit itself must be present; audit/opt-in alone is insufficient.
    if enforced & 1 == 0 {
        return Err(LoaderError {
            code: unverified,
            winerror: None,
        });
    }
    Ok(())
}

pub(crate) fn configure_loader() -> Result<(), LoaderError> {
    #[link(name = "kernel32")]
    extern "system" {
        fn SetDefaultDllDirectories(flags: u32) -> i32;
    }
    if unsafe { SetDefaultDllDirectories(0x800) } == 0 {
        return Err(LoaderError {
            code: "workspace_native_io",
            winerror: std::io::Error::last_os_error()
                .raw_os_error()
                .map(|n| n as u32),
        });
    }
    // Both Win32 policies store their respective enforcement flag in bit zero.
    // MicrosoftSignedOnly applies to future image loads; the installed image
    // and its startup dependencies are qualified separately.
    require_bit(
        ProcessSignaturePolicy,
        "workspace_signature_policy_unavailable",
        "workspace_signature_policy_unverified",
    )?;
    require_bit(
        ProcessExtensionPointDisablePolicy,
        "workspace_extension_policy_unavailable",
        "workspace_extension_policy_unverified",
    )
}
