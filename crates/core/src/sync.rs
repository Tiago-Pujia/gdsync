//! Keeps the local metadata mirror in step with Drive.
use crate::cache::Cache;
use crate::config::Config;
use crate::db::Db;
use crate::drive::{Drive, FOLDER_MIME};
use anyhow::{Context, Result};
use tracing::{debug, info};

const PAGE_TOKEN: &str = "page_token";

/// First run: grab the full tree or only selected folders.
pub async fn initial_sync(drive: &Drive, db: &Db, cfg: &Config) -> Result<()> {
    if db.kv_get(PAGE_TOKEN)?.is_some() {
        return Ok(());
    }
    info!("primera sincronización: descargando el árbol de carpetas…");
    let token = drive.start_page_token().await?;
    let root = drive.get_file("root").await?;
    let root_id = root.id.clone();
    db.upsert_root(&root)?;

    let mut n = 0;
    if cfg.is_syncing_all() {
        drive
            .list_all(|files| {
                n += files.len();
                db.upsert_many(&files)?;
                info!("{n} elementos…");
                Ok(())
            })
            .await?;
    } else {
        // Sincronización selectiva: solo cargar las carpetas elegidas y su contenido
        for folder_id in &cfg.sync_folders {
            if folder_id == "root" {
                continue;
            }
            if let Ok(mut folder_file) = drive.get_file(folder_id).await {
                // Hacer que la carpeta elegida cuelgue de la raíz local
                folder_file.parents = vec![root_id.clone()];
                db.upsert(&folder_file)?;
                n += 1;

                // Recorrer recursivamente sus subcarpetas y archivos
                let mut queue = vec![folder_file.id];
                while let Some(parent) = queue.pop() {
                    let children = drive.list_children(&parent).await?;
                    for child in &children {
                        if child.mime_type == FOLDER_MIME {
                            queue.push(child.id.clone());
                        }
                    }
                    n += children.len();
                    db.upsert_many(&children)?;
                }
            }
        }
    }

    db.kv_set(PAGE_TOKEN, &token)?;
    info!("árbol listo: {n} elementos sincronizados");
    Ok(())
}

/// Applies remote changes since the last poll. Returns how many were applied.
pub async fn poll_changes(drive: &Drive, db: &Db, cache: &Cache, cfg: &Config) -> Result<usize> {
    let token = db.kv_get(PAGE_TOKEN)?.context("falta la sincronización inicial")?;
    let (changes, next) = drive.changes(&token).await?;
    let syncing_all = cfg.is_syncing_all();

    for c in &changes {
        match &c.file {
            Some(f) if !c.removed && !f.trashed => {
                let relevant = syncing_all
                    || db.by_id(&f.id)?.is_some()
                    || f.parents.iter().any(|p| db.by_id(p).map(|opt| opt.is_some()).unwrap_or(false));

                if relevant {
                    if db.has_pending_trash(&f.id)? {
                        // Deleted locally; the trash just hasn't reached Drive yet.
                        continue;
                    }
                    if let Some(old) = db.by_id(&f.id)? {
                        if db.cache_local_gen(&f.id)? > 0 {
                            // Local changes not uploaded yet win: the pending upload will
                            // overwrite the remote content, so keep the local copy.
                            debug!("'{}' tiene cambios locales pendientes; se conserva la copia local", old.name);
                            db.upsert_metadata_only(f)?;
                            continue;
                        }
                        if old.md5 != f.md5_checksum {
                            cache.forget(&f.id); // stale copy; re-downloaded on next open
                        }
                    }
                    db.upsert(f)?;
                }
            }
            _ => {
                if db.by_id(&c.file_id)?.is_some() {
                    db.remove(&c.file_id)?;
                    cache.forget(&c.file_id);
                }
            }
        }
    }
    db.kv_set(PAGE_TOKEN, &next)?;
    Ok(changes.len())
}

/// Processes pending items in the upload queue (submitting local creates, edits, renames, deletes).
pub async fn process_upload_queue<F>(
    drive: &Drive,
    db: &Db,
    cache: &Cache,
    is_busy: F,
) -> Result<usize>
where
    F: Fn(&str) -> bool,
{
    let tasks = db.peek_pending_uploads(10)?;
    if tasks.is_empty() {
        return Ok(0);
    }
    let mut done = 0;
    for task in tasks {
        if (task.op == "create" || task.op == "update") && is_busy(&task.file_id) {
            debug!("posponiendo subida de '{}' (op: {}) porque el archivo sigue abierto para escritura", task.file_id, task.op);
            continue;
        }
        // Changes made from now on queue a new task instead of coalescing into this one.
        db.mark_upload_started(task.id)?;

        let res: Result<()> = async {
            match task.op.as_str() {
                "create" => {
                    let Some(item) = db.by_id(&task.file_id)? else {
                        info!("elemento local '{}' fue eliminado antes de subir; descartando tarea #{}", task.file_id, task.id);
                        db.complete_upload(task.id)?;
                        done += 1;
                        return Ok(());
                    };
                    let parent_id = item.parent_id.as_deref().unwrap_or("root");
                    if parent_id.starts_with("local_") {
                        anyhow::bail!("esperando a que el directorio padre '{}' se suba antes de subir '{}'", parent_id, item.name);
                    }
                    // Snapshot before reading the file: tells whether it changed during the upload.
                    let gen = db.cache_local_gen(&task.file_id)?;
                    let local_path = cache.path(&task.file_id);
                    info!("subiendo nuevo archivo '{}' desde '{}'", item.name, local_path.display());
                    let remote = if local_path.exists() {
                        drive.upload_file_path(&item.name, parent_id, &item.mime, &local_path).await?
                    } else {
                        drive.create_remote_file(&item.name, parent_id, &item.mime, Vec::new()).await?
                    };
                    let mtime = remote.modified_time.as_deref().and_then(crate::db::parse_rfc3339).unwrap_or(0);
                    let file_size = remote.size.as_deref().and_then(|s| s.parse::<u64>().ok()).unwrap_or(0);

                    // Bind the local item to its Drive id, unless it was deleted (or moved
                    // somewhere local-only) while uploading: then the remote copy must go.
                    let bound = {
                        let _id_guard = cache.id_lock();
                        match db.by_id(&task.file_id)? {
                            Some(cur) if !crate::names::is_temp_item(db, &cur) => {
                                let content = Some((gen, remote.md5_checksum.as_deref(), mtime, file_size));
                                let ok = db.replace_file_id(&task.file_id, &remote.id, content, mtime)?;
                                if ok && local_path.exists() {
                                    if let Err(e) = std::fs::rename(&local_path, cache.path(&remote.id)) {
                                        tracing::warn!("no se pudo renombrar la copia en caché de '{}': {e}", item.name);
                                    }
                                }
                                ok.then_some(cur)
                            }
                            _ => None,
                        }
                    };
                    db.complete_upload(task.id)?;
                    done += 1;

                    let Some(cur) = bound else {
                        info!("'{}' se borró localmente durante la subida; enviando la copia remota a la papelera", item.name);
                        if let Err(e) = drive.trash_remote_file(&remote.id).await {
                            tracing::warn!("no se pudo enviar a la papelera '{}': {e:#}; se reintentará", remote.id);
                            db.enqueue_upload(&remote.id, "trash", None)?;
                        }
                        return Ok(());
                    };
                    // Renames/moves done while uploading only changed the local row.
                    if cur.name != remote.name {
                        let payload = serde_json::json!({ "name": cur.name }).to_string();
                        db.enqueue_upload(&remote.id, "rename", Some(&payload))?;
                    }
                    let cur_parent = cur.parent_id.as_deref().unwrap_or("root");
                    if cur_parent != parent_id {
                        let payload = serde_json::json!({ "new_parent": cur_parent, "old_parent": parent_id }).to_string();
                        db.enqueue_upload(&remote.id, "move", Some(&payload))?;
                    }
                    cache.evict();
                }
                "update" => {
                    let Some(item) = db.by_id(&task.file_id)? else {
                        info!("elemento '{}' no encontrado para actualizar; descartando tarea #{}", task.file_id, task.id);
                        db.complete_upload(task.id)?;
                        done += 1;
                        return Ok(());
                    };
                    if task.file_id.starts_with("local_") {
                        anyhow::bail!("esperando a que se complete la subida inicial de '{}'", task.file_id);
                    }
                    let gen = db.cache_local_gen(&task.file_id)?;
                    let local_path = cache.path(&task.file_id);
                    if local_path.exists() {
                        let data_len = tokio::fs::metadata(&local_path).await?.len();
                        info!("subiendo cambios de '{}' ({data_len} bytes)", item.name);
                        let remote = drive.update_file_path(&task.file_id, &item.mime, &local_path).await?;
                        let mtime = remote.modified_time.as_deref().and_then(crate::db::parse_rfc3339).unwrap_or(0);
                        let size = remote.size.as_deref().and_then(|s| s.parse::<u64>().ok()).unwrap_or(data_len);
                        if !db.finish_content_upload(&task.file_id, gen, remote.md5_checksum.as_deref(), mtime, size)? {
                            debug!("'{}' cambió durante la subida; se volverá a subir", item.name);
                        }
                        cache.evict();
                    } else {
                        tracing::warn!("no hay copia local de '{}' para subir; descartando tarea #{}", item.name, task.id);
                    }
                    db.complete_upload(task.id)?;
                    done += 1;
                }
                "mkdir" => {
                    let Some(item) = db.by_id(&task.file_id)? else {
                        info!("carpeta local '{}' fue eliminada antes de crear; descartando tarea #{}", task.file_id, task.id);
                        db.complete_upload(task.id)?;
                        done += 1;
                        return Ok(());
                    };
                    let parent_id = item.parent_id.as_deref().unwrap_or("root");
                    if parent_id.starts_with("local_") {
                        anyhow::bail!("esperando a que el directorio padre '{}' se cree en Drive antes de crear '{}'", parent_id, item.name);
                    }
                    info!("creando carpeta remota '{}'", item.name);
                    let remote = drive.create_remote_folder(&item.name, parent_id).await?;
                    let mtime = remote.modified_time.as_deref().and_then(crate::db::parse_rfc3339).unwrap_or(0);
                    let bound = {
                        let _id_guard = cache.id_lock();
                        db.replace_file_id(&task.file_id, &remote.id, None, mtime)?
                    };
                    db.complete_upload(task.id)?;
                    done += 1;
                    if !bound {
                        info!("'{}' se borró localmente mientras se creaba; enviando la copia remota a la papelera", item.name);
                        if let Err(e) = drive.trash_remote_file(&remote.id).await {
                            tracing::warn!("no se pudo enviar a la papelera '{}': {e:#}; se reintentará", remote.id);
                            db.enqueue_upload(&remote.id, "trash", None)?;
                        }
                    }
                }
                "shortcut" => {
                    let Some(item) = db.by_id(&task.file_id)? else {
                        info!("acceso directo local '{}' fue eliminado antes de crear; descartando tarea #{}", task.file_id, task.id);
                        db.complete_upload(task.id)?;
                        done += 1;
                        return Ok(());
                    };
                    let parent_id = item.parent_id.as_deref().unwrap_or("root");
                    if parent_id.starts_with("local_") {
                        anyhow::bail!("esperando a que el directorio padre '{}' se cree en Drive antes de crear atajo '{}'", parent_id, item.name);
                    }
                    let target_id = task.payload.as_deref().and_then(|p| {
                        serde_json::from_str::<serde_json::Value>(p)
                            .ok()
                            .and_then(|v| v.get("target_id").and_then(|t| t.as_str()).map(|s| s.to_string()))
                    }).or_else(|| item.shortcut_target_id());

                    let Some(target_id) = target_id else {
                        anyhow::bail!("tarea de atajo #{} no contiene target_id válido", task.id);
                    };

                    info!("creando acceso directo remoto '{}' apuntando a '{}'", item.name, target_id);
                    let remote = drive.create_remote_shortcut(&item.name, parent_id, &target_id).await?;
                    let mtime = remote.modified_time.as_deref().and_then(crate::db::parse_rfc3339).unwrap_or(0);
                    let bound = {
                        let _id_guard = cache.id_lock();
                        db.replace_file_id(&task.file_id, &remote.id, None, mtime)?
                    };
                    db.complete_upload(task.id)?;
                    done += 1;
                    if !bound {
                        info!("'{}' se borró localmente mientras se creaba; enviando la copia remota a la papelera", item.name);
                        if let Err(e) = drive.trash_remote_file(&remote.id).await {
                            tracing::warn!("no se pudo enviar a la papelera '{}': {e:#}; se reintentará", remote.id);
                            db.enqueue_upload(&remote.id, "trash", None)?;
                        }
                    }
                }
                "trash" => {
                    info!("enviando a la papelera '{}'", task.file_id);
                    if !task.file_id.starts_with("local_") {
                        if let Err(e) = drive.trash_remote_file(&task.file_id).await {
                            let msg = e.to_string();
                            if !msg.contains("404") {
                                return Err(e);
                            }
                            debug!("elemento '{}' ya no existía en Drive al enviar a papelera", task.file_id);
                        }
                    }
                    db.complete_upload(task.id)?;
                    done += 1;
                }
                "rename" => {
                    if let Some(payload) = &task.payload {
                        if let Ok(v) = serde_json::from_str::<serde_json::Value>(payload) {
                            if let Some(new_name) = v.get("name").and_then(|n| n.as_str()) {
                                if !task.file_id.starts_with("local_") {
                                    if let Err(e) = drive.rename_remote_file(&task.file_id, new_name).await {
                                        let msg = e.to_string();
                                        if !msg.contains("404") {
                                            return Err(e);
                                        }
                                        debug!("elemento '{}' ya no existía en Drive al renombrar", task.file_id);
                                    }
                                }
                            }
                        }
                    }
                    db.complete_upload(task.id)?;
                    done += 1;
                }
                "move" => {
                    if let Some(payload) = &task.payload {
                        if let Ok(v) = serde_json::from_str::<serde_json::Value>(payload) {
                            if let (Some(new_parent), Some(old_parent)) = (
                                v.get("new_parent").and_then(|n| n.as_str()),
                                v.get("old_parent").and_then(|n| n.as_str()),
                            ) {
                                if !task.file_id.starts_with("local_") {
                                    if let Err(e) = drive.move_remote_file(&task.file_id, new_parent, old_parent).await {
                                        let msg = e.to_string();
                                        if !msg.contains("404") {
                                            return Err(e);
                                        }
                                        debug!("elemento '{}' ya no existía en Drive al mover", task.file_id);
                                    }
                                }
                            }
                        }
                    }
                    db.complete_upload(task.id)?;
                    done += 1;
                }
                _ => {
                    db.complete_upload(task.id)?;
                }
            }
            Ok(())
        }.await;

        if let Err(e) = res {
            tracing::warn!("error procesando subida de tarea #{}: {e:#}", task.id);
            let next_status = if task.attempts >= 4 { "failed" } else { "pending" };
            let _ = db.update_upload_status(task.id, next_status, Some(&e.to_string()));
        }
    }
    Ok(done)
}
