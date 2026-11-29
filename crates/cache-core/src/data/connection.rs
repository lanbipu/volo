//! SQLite connection management. Wraps a single connection in an Arc<Mutex>
//! suitable for sharing across Tauri command handlers (Tauri commands are
//! invoked on a thread pool so we need interior mutability).

use crate::error::{VoloError, VoloResult};
use rusqlite::Connection;
use std::path::Path;
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Duration;

pub type Db = Arc<Mutex<Connection>>;

/// Acquire the SQLite connection lock without panicking on a poisoned mutex.
pub fn lock_db(db: &Db) -> VoloResult<MutexGuard<'_, Connection>> {
    db.lock()
        .map_err(|_| VoloError::OperationFailed("database connection mutex poisoned".into()))
}

pub fn open(path: &Path) -> VoloResult<Db> {
    let conn = Connection::open(path)?;
    // Set busy_timeout BEFORE switching journal_mode so concurrent readers/writers
    // (GUI + voloctl CLI) wait up to 5s instead of immediately failing SQLITE_BUSY,
    // including during the WAL pragma itself.
    conn.busy_timeout(Duration::from_millis(5000))?;
    conn.pragma_update(None, "journal_mode", "WAL")?;
    conn.pragma_update(None, "foreign_keys", "ON")?;
    Ok(Arc::new(Mutex::new(conn)))
}

pub fn open_in_memory() -> VoloResult<Db> {
    let conn = Connection::open_in_memory()?;
    conn.busy_timeout(Duration::from_millis(5000))?;
    conn.pragma_update(None, "foreign_keys", "ON")?;
    Ok(Arc::new(Mutex::new(conn)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[test]
    fn open_creates_database_file() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("test.sqlite");
        let _db = open(&path).unwrap();
        assert!(path.exists());
    }

    #[test]
    fn open_in_memory_returns_usable_connection() {
        let db = open_in_memory().unwrap();
        let conn = lock_db(&db).unwrap();
        let result: i32 = conn.query_row("SELECT 1", [], |r| r.get(0)).unwrap();
        assert_eq!(result, 1);
    }

    #[test]
    fn wal_mode_and_busy_timeout_are_enabled_for_file_db() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("test.sqlite");
        let db = open(&path).unwrap();
        let conn = lock_db(&db).unwrap();
        let mode: String = conn.query_row("PRAGMA journal_mode", [], |r| r.get(0)).unwrap();
        assert_eq!(mode.to_lowercase(), "wal");
        let timeout_ms: i64 = conn.query_row("PRAGMA busy_timeout", [], |r| r.get(0)).unwrap();
        assert_eq!(timeout_ms, 5000);
    }

    #[test]
    fn lock_db_returns_error_instead_of_panicking_on_poisoned_mutex() {
        let db = open_in_memory().unwrap();
        let db_clone = db.clone();
        let _ = std::thread::spawn(move || {
            let _guard = db_clone.lock().unwrap();
            panic!("intentional poison");
        })
        .join();
        let err = lock_db(&db).expect_err("poisoned db lock must return Err");
        assert!(matches!(err, VoloError::OperationFailed(_)));
    }

    #[test]
    fn concurrent_two_connection_writes_wait_instead_of_sqlite_busy() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("concurrent.sqlite");
        let db1 = open(&path).unwrap();
        {
            let conn = lock_db(&db1).unwrap();
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, v TEXT)", [])
                .unwrap();
        }
        let db2 = open(&path).unwrap();

        let (tx, rx) = std::sync::mpsc::channel();
        let writer1 = std::thread::spawn(move || {
            let conn = lock_db(&db1).unwrap();
            conn.execute_batch("BEGIN IMMEDIATE; INSERT INTO items (v) VALUES ('a');")
                .unwrap();
            tx.send(()).unwrap();
            std::thread::sleep(Duration::from_millis(120));
            conn.execute_batch("COMMIT;").unwrap();
        });

        rx.recv().unwrap();
        let writer2 = std::thread::spawn(move || {
            let conn = lock_db(&db2).unwrap();
            conn.execute("INSERT INTO items (v) VALUES ('b')", [])
                .unwrap();
        });

        writer1.join().unwrap();
        writer2.join().unwrap();

        let verify = open(&path).unwrap();
        let conn = lock_db(&verify).unwrap();
        let count: i64 = conn
            .query_row("SELECT COUNT(*) FROM items", [], |r| r.get(0))
            .unwrap();
        assert_eq!(count, 2);
    }
}
