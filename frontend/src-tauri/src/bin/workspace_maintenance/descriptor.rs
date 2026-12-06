//! Object-only DACL planning for the fixed workspace maintenance capabilities.
//! The input is a self-relative descriptor read from an already held object.

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Capability {
    Count,
    Read,
    Delete,
}

#[cfg(test)]
mod tests {
    use super::*;

    fn account(rid: u32) -> Vec<u8> {
        let mut result = vec![1, 5, 0, 0, 0, 0, 0, 5];
        for part in [21u32, 0, 0, 0, rid] {
            result.extend_from_slice(&part.to_le_bytes());
        }
        result
    }
    fn allow(sid: &[u8], flags: u8, mask: u32) -> Vec<u8> {
        let mut result = vec![0, flags];
        result.extend_from_slice(&((8 + sid.len()) as u16).to_le_bytes());
        result.extend_from_slice(&mask.to_le_bytes());
        result.extend_from_slice(sid);
        result
    }
    fn sample(control: u16, flags: u8) -> Descriptor {
        Descriptor {
            owner: account(124),
            group: account(513),
            control,
            revision: 2,
            entries: vec![
                allow(&account(124), 0, 0x1f01ff),
                allow(&account(125), flags, 0x1f01ff),
            ],
        }
    }
    fn raw(sd: &Descriptor) -> Vec<u8> {
        let mut value = vec![1, 0];
        value.extend_from_slice(&sd.control.to_le_bytes());
        for offset in [
            20,
            20 + sd.owner.len(),
            0,
            20 + sd.owner.len() + sd.group.len(),
        ] {
            value.extend_from_slice(&(offset as u32).to_le_bytes());
        }
        value.extend_from_slice(&sd.owner);
        value.extend_from_slice(&sd.group);
        value.extend_from_slice(&sd.acl_bytes().unwrap());
        value
    }

    #[test]
    fn exact_descriptor_and_minimal_noninheritable_grants() {
        let host = account(135);
        for (cap, directory, mask) in [
            (Capability::Count, true, 0x1000a1),
            (Capability::Count, false, 0x80),
            (Capability::Read, true, 0x1000a1),
            (Capability::Read, false, 0x120089),
            (Capability::Delete, true, 0x10000),
            (Capability::Delete, false, 0x10000),
        ] {
            let before = sample(0x9404, 0x13);
            let next = before
                .plan(&before.owner, &host, cap, directory)
                .unwrap()
                .unwrap();
            assert_eq!(
                next.entries,
                [
                    before.entries[0].clone(),
                    allow(&host, 0, mask),
                    before.entries[1].clone()
                ]
            );
            assert_eq!(next.owner, before.owner);
            assert_eq!(next.group, before.group);
            assert_eq!(next.control, before.control);
            assert_eq!(Descriptor::from_query(&raw(&next)).unwrap(), next);
            assert_eq!(
                next.plan(&before.owner, &host, cap, directory).unwrap(),
                None
            );
        }
        let before = sample(0x8404, 0x08);
        assert!(before
            .plan(&before.owner, &account(125), Capability::Count, false)
            .unwrap()
            .is_some());
    }

    #[test]
    fn inheritance_controls_are_not_consumed_as_persistent_bits() {
        for (before, incoming) in [
            (0x8004, 0),
            (0x9004, 0x1000),
            (0x8404, 0x500),
            (0x9404, 0x1500),
        ] {
            assert_eq!(sample(before, 0).update_control(), incoming);
        }
        assert!(sample(0x8504, 0)
            .plan(&account(124), &account(135), Capability::Read, false)
            .is_err());
    }

    #[test]
    fn invalid_owners_and_unsupported_acl_never_form_a_grant() {
        let before = sample(0x9004, 0x13);
        for (actor, host) in [
            (account(523), account(135)),
            (account(124), account(124)),
            (account(124), vec![0; 28]),
        ] {
            assert!(before
                .plan(&actor, &host, Capability::Delete, false)
                .is_err());
        }
        for kind in [1, 5, 9] {
            let mut malformed = before.clone();
            malformed.entries[0][0] = kind;
            assert_eq!(Descriptor::from_query(&raw(&malformed)), Err(UNSUPPORTED));
        }
        let mut invalid = raw(&before);
        invalid[16..20].copy_from_slice(&0xffffffffu32.to_le_bytes());
        assert_eq!(Descriptor::from_query(&invalid), Err(INVALID));
        assert_eq!(Descriptor::from_query(&raw(&before)[..19]), Err(INVALID));
    }
}

impl Capability {
    fn mask(self, directory: bool) -> u32 {
        match (self, directory) {
            (Self::Count | Self::Read, true) => 0x1000a1, // Synchronize, attributes, traverse, list.
            (Self::Count, false) => 0x80,                 // Read attributes only.
            (Self::Read, false) => 0x120089,              // Mapped FILE_GENERIC_READ.
            (Self::Delete, _) => 0x10000,                 // DELETE on this object.
        }
    }
}

type Result<T> = std::result::Result<T, &'static str>;
const INVALID: &str = "workspace_invalid_descriptor";
const UNSUPPORTED: &str = "workspace_unsupported_acl";

fn word(bytes: &[u8]) -> Result<u16> {
    Ok(u16::from_le_bytes(bytes.try_into().map_err(|_| INVALID)?))
}

fn dword(bytes: &[u8]) -> Result<u32> {
    Ok(u32::from_le_bytes(bytes.try_into().map_err(|_| INVALID)?))
}

fn sid_at(bytes: &[u8], offset: usize) -> Result<&[u8]> {
    let start = bytes.get(offset..).ok_or(INVALID)?;
    if start.len() < 8 || start[0] != 1 || !(1..=15).contains(&start[1]) {
        return Err(INVALID);
    }
    start.get(..8 + usize::from(start[1]) * 4).ok_or(INVALID)
}

pub(crate) fn account_sid(sid: &[u8]) -> bool {
    sid.len() == 28
        && sid[0] == 1
        && sid[1] == 5
        && ((sid[2..8] == [0, 0, 0, 0, 0, 5] && sid[8..12] == 21u32.to_le_bytes())
            || (sid[2..8] == [0, 0, 0, 0, 0, 12] && sid[8..12] == 1u32.to_le_bytes()))
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Descriptor {
    pub(crate) owner: Vec<u8>,
    group: Vec<u8>,
    pub(crate) control: u16,
    revision: u8,
    entries: Vec<Vec<u8>>,
}

impl Descriptor {
    pub(crate) fn check_supplier(&self, host: &[u8]) -> Result<()> {
        if self.owner != host {
            return Err("workspace_request_owner_mismatch");
        }
        // SYSTEM, Administrators, and OWNER RIGHTS. Other principals can only
        // read/execute an operation ticket or its parent.
        let system = [1, 1, 0, 0, 0, 0, 0, 5, 18, 0, 0, 0];
        let admins = [1, 2, 0, 0, 0, 0, 0, 5, 32, 0, 0, 0, 32, 2, 0, 0];
        let owner_rights = [1, 1, 0, 0, 0, 0, 0, 3, 4, 0, 0, 0];
        for entry in &self.entries {
            let sid = &entry[8..];
            if entry[1] & 0x08 != 0
                || sid == host
                || sid == system
                || sid == admins
                || sid == owner_rights
            {
                continue;
            }
            if dword(&entry[4..8])? & !0xa01200a9 != 0 {
                return Err("workspace_request_writable");
            }
        }
        Ok(())
    }
    pub(crate) fn from_query(raw: &[u8]) -> Result<Self> {
        let header = raw.get(..20).ok_or(INVALID)?;
        let control = word(&header[2..4])?;
        // DACL, owner and group are requested. Never load or write the SACL.
        if header[0] != 1 || control & 0x8004 != 0x8004 {
            return Err(INVALID);
        }
        let offset = |position: usize| -> Result<usize> {
            let value = dword(&header[position..position + 4])? as usize;
            if value < header.len() || value % 4 != 0 {
                return Err(INVALID);
            }
            Ok(value)
        };
        let owner = sid_at(raw, offset(4)?)?.to_vec();
        let group = sid_at(raw, offset(8)?)?.to_vec();
        let acl = raw.get(offset(16)?..).ok_or(INVALID)?;
        let acl_header = acl.get(..8).ok_or(INVALID)?;
        let revision = acl_header[0];
        if !matches!(revision, 2 | 4) || acl_header[1] != 0 || acl_header[6..8] != [0, 0] {
            return Err(UNSUPPORTED);
        }
        let size = usize::from(word(&acl_header[2..4])?);
        let count = usize::from(word(&acl_header[4..6])?);
        let mut rest = acl.get(8..size).ok_or(INVALID)?;
        if count > rest.len() / 4 {
            return Err(INVALID);
        }
        let mut entries = Vec::with_capacity(count);
        for _ in 0..count {
            let ace_header = rest.get(..4).ok_or(INVALID)?;
            // Existing deny, object-specific, callback and unrecognised ACEs are ineligible.
            if ace_header[0] != 0 {
                return Err(UNSUPPORTED);
            }
            let length = usize::from(word(&ace_header[2..4])?);
            let ace = rest.get(..length).ok_or(INVALID)?;
            if sid_at(ace, 8)?.len() + 8 != length {
                return Err(INVALID);
            }
            entries.push(ace.to_vec());
            rest = &rest[length..];
        }
        Ok(Self {
            owner,
            group,
            control,
            revision,
            entries,
        })
    }

    pub(crate) fn plan(
        &self,
        known_actor: &[u8],
        host: &[u8],
        capability: Capability,
        directory: bool,
    ) -> Result<Option<Self>> {
        if !account_sid(host) || !account_sid(known_actor) || known_actor == host {
            return Err("workspace_invalid_host_identity");
        }
        if self.owner != known_actor {
            return Err("workspace_owner_mismatch");
        }
        let mask = capability.mask(directory);
        for entry in &self.entries {
            if entry[1] & 0x08 == 0 && entry[8..] == *host && dword(&entry[4..8])? & mask == mask {
                return Ok(None);
            }
        }
        if self.control & 0x0100 != 0 {
            return Err("workspace_unsupported_descriptor");
        }
        let mut result = self.clone();
        let mut ace = vec![0, 0]; // ACCESS_ALLOWED_ACE, object only.
        ace.extend_from_slice(&((8 + host.len()) as u16).to_le_bytes());
        ace.extend_from_slice(&mask.to_le_bytes());
        ace.extend_from_slice(host);
        let index = self.entries.iter().position(|entry| entry[1] & 0x10 != 0);
        result
            .entries
            .insert(index.unwrap_or(self.entries.len()), ace);
        result.acl_size()?;
        Ok(Some(result))
    }

    fn acl_size(&self) -> Result<u16> {
        u16::try_from(8 + self.entries.iter().map(Vec::len).sum::<usize>())
            .map_err(|_| "workspace_acl_too_large")
    }

    pub(crate) fn acl_bytes(&self) -> Result<Vec<u8>> {
        let size = self.acl_size()?;
        let mut acl = Vec::with_capacity(size.into());
        acl.extend_from_slice(&[self.revision, 0]);
        acl.extend_from_slice(&size.to_le_bytes());
        acl.extend_from_slice(&(self.entries.len() as u16).to_le_bytes());
        acl.extend_from_slice(&[0, 0]);
        acl.extend(self.entries.iter().flatten());
        Ok(acl)
    }

    pub(crate) fn update_control(&self) -> u16 {
        // The kernel consumes AUTO_INHERIT_REQ. AUTO_INHERITED survives only
        // if the incoming descriptor pairs it with that request bit.
        let inheritance = self.control & 0x1500;
        if inheritance & 0x0400 != 0 {
            inheritance | 0x0100
        } else {
            inheritance
        }
    }
}
