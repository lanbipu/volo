//! Cross-platform secret store: AES-GCM-256 encrypted file, key in a 0600 file
//! next to the config dir. Replaces DPAPI (Windows-only). Holds managed-share /
//! SMB / service secrets that the operator must keep (not just re-provision).
use crate::error::{VoloError, VoloResult};
use aes_gcm::{
    aead::{Aead, KeyInit},
    Aes256Gcm, Key, Nonce,
};
use rand::RngCore;
use std::collections::BTreeMap;
use std::fs::{File, OpenOptions};
use std::io::Write;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};

static TMP_SEQ: AtomicU64 = AtomicU64::new(0);

/// Canonical Mode-B SMB share secret alias for `machine` + `svc_user`.
/// Uses the LAN-9 stable `machine.uid` (immune to IP/hostname churn) and
/// falls back to `machine.hostname` only for rows that lack a uid.
pub fn share_secret_alias(machine: &crate::data::Machine, svc_user: &str) -> String {
    let key = machine
        .uid
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(machine.hostname.as_str());
    format!("UECM:share:{key}:{svc_user}")
}

/// Ordered candidate aliases for reading a Mode-B share secret when no
/// `share_configs.credential_alias` row is available (or when falling back
/// across legacy aliases written before alias unification).
pub fn share_secret_candidate_aliases(
    machine: &crate::data::Machine,
    share_name: &str,
    svc_user: &str,
) -> Vec<String> {
    let mut out = Vec::new();
    let mut push_unique = |alias: String| {
        if !out.contains(&alias) {
            out.push(alias);
        }
    };
    push_unique(share_secret_alias(machine, svc_user));
    push_unique(format!("UECM:share:{}:{svc_user}", machine.hostname));
    push_unique(format!("UECM:share:{}:{svc_user}", machine.ip));
    push_unique(format!("share-{}-{share_name}", machine.ip));
    push_unique(format!("share-{}-{share_name}", machine.hostname));
    out
}

pub struct SecretStore {
    dir: PathBuf,
}

impl SecretStore {
    pub fn from_config() -> VoloResult<Self> {
        Ok(Self {
            dir: crate::startup::resolve_config_dir()?,
        })
    }

    pub fn from_dir(dir: PathBuf) -> Self {
        Self { dir }
    }

    fn key_path(&self) -> PathBuf {
        self.dir.join("uecm_secrets.key")
    }
    fn store_path(&self) -> PathBuf {
        self.dir.join("uecm_secrets.bin")
    }
    fn lock_path(&self) -> PathBuf {
        self.dir.join("uecm_secrets.lock")
    }

    fn open_lock_file(&self) -> VoloResult<File> {
        std::fs::create_dir_all(&self.dir)?;
        let mut opts = OpenOptions::new();
        opts.read(true).write(true).create(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            opts.mode(0o600);
        }
        Ok(opts.open(self.lock_path())?)
    }

    fn lock_exclusive(&self) -> VoloResult<File> {
        let f = self.open_lock_file()?;
        f.lock()?;
        Ok(f)
    }

    fn lock_shared(&self) -> VoloResult<File> {
        let f = self.open_lock_file()?;
        f.lock_shared()?;
        Ok(f)
    }

    /// Read an existing 32-byte AES key without ever creating or mutating disk
    /// state. Used by read-only paths (under `lock_shared`) so a missing key
    /// next to an existing ciphertext store can never race to write a new key.
    fn load_key(&self) -> VoloResult<[u8; 32]> {
        let kp = self.key_path();
        if !kp.exists() {
            return Err(VoloError::Configuration("secrets key missing".into()));
        }
        let b = std::fs::read(&kp)?;
        if b.len() != 32 {
            return Err(VoloError::Configuration("bad secrets key length".into()));
        }
        let mut k = [0u8; 32];
        k.copy_from_slice(&b);
        Ok(k)
    }

    fn load_or_create_key(&self) -> VoloResult<[u8; 32]> {
        let kp = self.key_path();
        if kp.exists() {
            self.load_key()
        } else {
            std::fs::create_dir_all(&self.dir)?;
            let mut k = [0u8; 32];
            rand::rngs::OsRng.fill_bytes(&mut k);
            // Create the key file atomically with 0600 so the raw AES key is
            // never world-readable, not even for the window between create and
            // chmod. create_new also rejects a pre-existing file (TOCTOU).
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;
                let mut f = OpenOptions::new()
                    .write(true)
                    .create_new(true)
                    .mode(0o600)
                    .open(&kp)?;
                if let Err(e) = f.write_all(&k) {
                    let _ = std::fs::remove_file(&kp);
                    return Err(e.into());
                }
                let _ = f.sync_all();
            }
            #[cfg(not(unix))]
            {
                let mut f = OpenOptions::new()
                    .write(true)
                    .create_new(true)
                    .open(&kp)?;
                if let Err(e) = f.write_all(&k) {
                    let _ = std::fs::remove_file(&kp);
                    return Err(e.into());
                }
                let _ = f.sync_all();
            }
            Ok(k)
        }
    }

    fn read_all_unlocked(&self) -> VoloResult<BTreeMap<String, String>> {
        let sp = self.store_path();
        if !sp.exists() {
            return Ok(BTreeMap::new());
        }
        let key = self.load_key()?;
        let blob = std::fs::read(&sp)?;
        if blob.len() < 12 {
            return Err(VoloError::Configuration("secrets store too short".into()));
        }
        let (nonce, ct) = blob.split_at(12);
        let cipher = Aes256Gcm::new(Key::<Aes256Gcm>::from_slice(&key));
        let pt = cipher
            .decrypt(Nonce::from_slice(nonce), ct)
            .map_err(|_| VoloError::Configuration("secrets decrypt failed".into()))?;
        serde_json::from_slice(&pt)
            .map_err(|e| VoloError::Configuration(format!("secrets parse: {e}")))
    }

    fn write_all_unlocked(&self, map: &BTreeMap<String, String>) -> VoloResult<()> {
        let key = self.load_or_create_key()?;
        let cipher = Aes256Gcm::new(Key::<Aes256Gcm>::from_slice(&key));
        let mut nonce = [0u8; 12];
        rand::rngs::OsRng.fill_bytes(&mut nonce);
        let pt = serde_json::to_vec(map)
            .map_err(|e| VoloError::Configuration(format!("secrets serialize: {e}")))?;
        let ct = cipher
            .encrypt(Nonce::from_slice(&nonce), pt.as_ref())
            .map_err(|_| VoloError::Configuration("secrets encrypt failed".into()))?;
        let mut out = Vec::with_capacity(12 + ct.len());
        out.extend_from_slice(&nonce);
        out.extend_from_slice(&ct);

        let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let tmp_path = self
            .dir
            .join(format!("uecm_secrets.bin.tmp.{}.{seq}", std::process::id()));
        {
            let mut opts = OpenOptions::new();
            opts.write(true).create_new(true);
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;
                opts.mode(0o600);
            }
            let mut f = opts.open(&tmp_path)?;
            if let Err(e) = f.write_all(&out).and_then(|_| f.sync_all()) {
                let _ = std::fs::remove_file(&tmp_path);
                return Err(e.into());
            }
        }
        let dest = self.store_path();
        if let Err(e) = std::fs::rename(&tmp_path, &dest) {
            let _ = std::fs::remove_file(&tmp_path);
            return Err(e.into());
        }
        Ok(())
    }

    pub fn put(&self, alias: &str, secret: &str) -> VoloResult<()> {
        let _lock = self.lock_exclusive()?;
        let mut m = self.read_all_unlocked()?;
        m.insert(alias.to_string(), secret.to_string());
        self.write_all_unlocked(&m)
    }

    fn is_uninitialized(&self) -> bool {
        !self.dir.exists() || (!self.store_path().exists() && !self.lock_path().exists())
    }

    pub fn get(&self, alias: &str) -> VoloResult<Option<String>> {
        if self.is_uninitialized() {
            return Ok(None);
        }
        let _lock = self.lock_shared()?;
        Ok(self.read_all_unlocked()?.get(alias).cloned())
    }

    /// Return the first `(alias, secret)` present in the store from `aliases`
    /// under a single shared lock.
    pub fn get_first(&self, aliases: &[String]) -> VoloResult<Option<(String, String)>> {
        if self.is_uninitialized() {
            return Ok(None);
        }
        let _lock = self.lock_shared()?;
        let m = self.read_all_unlocked()?;
        for alias in aliases {
            if let Some(secret) = m.get(alias) {
                return Ok(Some((alias.clone(), secret.clone())));
            }
        }
        Ok(None)
    }

    pub fn delete(&self, alias: &str) -> VoloResult<()> {
        let _lock = self.lock_exclusive()?;
        let mut m = self.read_all_unlocked()?;
        m.remove(alias);
        self.write_all_unlocked(&m)
    }

    /// List all stored aliases (keys only — never the secrets), sorted. Backs the
    /// `secret list` CLI command without exposing any plaintext.
    pub fn list(&self) -> VoloResult<Vec<String>> {
        if self.is_uninitialized() {
            return Ok(Vec::new());
        }
        let _lock = self.lock_shared()?;
        let mut keys: Vec<String> = self.read_all_unlocked()?.into_keys().collect();
        keys.sort();
        Ok(keys)
    }
}

/// Read a share's svc secret from the SecretStore. Returns `None` when the
/// alias has no stored secret.
///
/// (Kept its name across the SSH migration for its four call sites. The legacy
/// DPAPI fallback + self-healing migration were removed in P5b — the
/// cross-platform SecretStore is the only home now.)
pub fn get_share_secret_migrating(alias: &str) -> VoloResult<Option<String>> {
    SecretStore::from_config()?.get(alias)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn store_in(dir: &std::path::Path) -> SecretStore {
        SecretStore {
            dir: dir.to_path_buf(),
        }
    }

    #[test]
    fn put_get_delete_round_trip() {
        let tmp = tempfile::tempdir().unwrap();
        let s = store_in(tmp.path());
        assert_eq!(s.get("smb-ddc").unwrap(), None);
        s.put("smb-ddc", "Sup3r$ecret!").unwrap();
        assert_eq!(s.get("smb-ddc").unwrap().as_deref(), Some("Sup3r$ecret!"));
        s.put("other", "second").unwrap();
        assert_eq!(s.get("other").unwrap().as_deref(), Some("second"));
        // overwrite keeps the rest
        s.put("smb-ddc", "rotated").unwrap();
        assert_eq!(s.get("smb-ddc").unwrap().as_deref(), Some("rotated"));
        assert_eq!(s.get("other").unwrap().as_deref(), Some("second"));
        s.delete("smb-ddc").unwrap();
        assert_eq!(s.get("smb-ddc").unwrap(), None);
        assert_eq!(s.get("other").unwrap().as_deref(), Some("second"));
    }

    #[test]
    fn store_file_is_encrypted_not_plaintext() {
        let tmp = tempfile::tempdir().unwrap();
        let s = store_in(tmp.path());
        s.put("alias", "PlaintextNeedle42").unwrap();
        let blob = std::fs::read(tmp.path().join("uecm_secrets.bin")).unwrap();
        assert!(
            !blob.windows(b"PlaintextNeedle42".len()).any(|w| w == b"PlaintextNeedle42"),
            "secret leaked in plaintext"
        );
    }

    #[cfg(unix)]
    #[test]
    fn key_file_is_created_0600() {
        use std::os::unix::fs::PermissionsExt;
        let tmp = tempfile::tempdir().unwrap();
        let s = store_in(tmp.path());
        s.put("a", "b").unwrap();
        let mode = std::fs::metadata(tmp.path().join("uecm_secrets.key"))
            .unwrap()
            .permissions()
            .mode()
            & 0o777;
        assert_eq!(mode, 0o600, "key file must be 0600, got {mode:o}");
    }

    #[test]
    fn bad_key_length_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        std::fs::write(tmp.path().join("uecm_secrets.key"), b"too-short").unwrap();
        let s = store_in(tmp.path());
        assert!(s.put("a", "b").is_err());
    }

    #[test]
    fn concurrent_puts_preserve_all_entries_without_corruption() {
        let tmp = tempfile::tempdir().unwrap();
        let dir = tmp.path().to_path_buf();
        let mut handles = Vec::new();
        for t in 0..8 {
            let d = dir.clone();
            handles.push(std::thread::spawn(move || {
                let store = SecretStore::from_dir(d);
                for i in 0..10 {
                    store
                        .put(&format!("k-{t}-{i}"), &format!("val-{t}-{i}"))
                        .unwrap();
                }
            }));
        }
        for h in handles {
            h.join().unwrap();
        }
        let store = SecretStore::from_dir(dir);
        let keys = store.list().unwrap();
        assert_eq!(keys.len(), 80, "all 80 concurrent writes must survive");
        for t in 0..8 {
            for i in 0..10 {
                assert_eq!(
                    store.get(&format!("k-{t}-{i}")).unwrap().as_deref(),
                    Some(format!("val-{t}-{i}").as_str())
                );
            }
        }
    }

    #[test]
    fn share_secret_alias_prefers_stable_machine_uid_and_falls_back_to_hostname() {
        let mut m = crate::data::Machine::new("RazerPC", "192.168.10.22");
        m.uid = Some("uid-razer-001".into());
        assert_eq!(
            share_secret_alias(&m, "ddc-svc"),
            "UECM:share:uid-razer-001:ddc-svc"
        );
        let candidates = share_secret_candidate_aliases(&m, "DDC", "ddc-svc");
        assert_eq!(
            candidates,
            vec![
                "UECM:share:uid-razer-001:ddc-svc",
                "UECM:share:RazerPC:ddc-svc",
                "UECM:share:192.168.10.22:ddc-svc",
                "share-192.168.10.22-DDC",
                "share-RazerPC-DDC",
            ]
        );

        let no_uid = crate::data::Machine::new("LegacyHost", "10.0.0.5");
        assert_eq!(
            share_secret_alias(&no_uid, "ddc-svc"),
            "UECM:share:LegacyHost:ddc-svc"
        );
    }

    #[test]
    fn read_only_probes_never_create_lock_or_key_files() {
        let tmp = tempfile::tempdir().unwrap();
        let nested = tmp.path().join("nonexistent-dir");
        let s = store_in(&nested);
        assert_eq!(s.get("missing").unwrap(), None);
        assert_eq!(s.list().unwrap(), Vec::<String>::new());
        assert!(!nested.exists(), "read-only calls must not create directory");

        // Existing store without key must fail cleanly without creating a key file.
        let s2 = store_in(tmp.path());
        std::fs::write(tmp.path().join("uecm_secrets.bin"), b"0123456789abcdef").unwrap();
        assert!(s2.get("x").is_err());
        assert!(
            !tmp.path().join("uecm_secrets.key").exists(),
            "read path must never synthesize a fresh key file"
        );
    }
}
