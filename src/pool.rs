//! Thread pools that survive a `fork()`.
//!
//! rayon's global pool must not be used from Python: after `os.fork()` (for example
//! `multiprocessing` on Linux) the child inherits the pool but not its threads, and
//! waiting for them blocks it forever. Here the pool remembers which process created
//! it, and any other process creates its own.

use std::sync::{Arc, Mutex};

use rayon::{ThreadPool, ThreadPoolBuilder};

struct Entry {
    process: u32,
    /// Number of threads requested (0 = as many as processors).
    threads: usize,
    pool: Arc<ThreadPool>,
}

pub struct SharedPool(Mutex<Option<Entry>>);

impl SharedPool {
    pub const fn new() -> Self {
        SharedPool(Mutex::new(None))
    }

    /// The pool with this number of threads (0 = as many as processors), or `None`
    /// if it cannot be used now; then the caller must do the work by itself.
    pub fn get(&self, threads: usize) -> Option<Arc<ThreadPool>> {
        // Never wait: if the process was forked while another thread held the lock,
        // nobody will release it.
        let mut current = self.0.try_lock().ok()?;
        let process = std::process::id();
        if let Some(entry) = &*current
            && entry.process == process
            && entry.threads == threads
        {
            return Some(entry.pool.clone());
        }
        let pool = Arc::new(ThreadPoolBuilder::new().num_threads(threads).build().ok()?);
        let old = current.replace(Entry { process, threads, pool: pool.clone() });
        if let Some(old) = old
            && old.process != process
        {
            // Its threads are not here, so there is nobody to tell to finish.
            std::mem::forget(old);
        }
        Some(pool)
    }
}
