"""The public methods and their kinds (spec 3.3), for clients that do not have the manager."""

from typing import Literal

Kind = Literal["read", "write", "idempotent"]

# Kept by hand; a test keeps it equal to the Gateway's registry.
METHODS: dict[str, Kind] = {
    # messages
    "save_message": "write",
    "get_messages": "read",
    "execute_query": "read",
    # files
    "save_file": "write",
    "delete_file": "idempotent",
    "register_external_file": "idempotent",
    "update_file_status": "idempotent",
    "read_file": "read",
    "get_file_info": "read",
    "list_files": "read",
    "detect_changes": "read",
    # index objects
    "upsert_item": "idempotent",
    "delete_items": "idempotent",
    "save_content": "idempotent",
    "get_item": "read",
    "list_children": "read",
    "read_content": "read",
    # search
    "replace_chunks": "idempotent",
    "search_fts": "read",
    "search_vector": "read",
    # graph
    "add_edges": "idempotent",
    "replace_edges_from": "idempotent",
    "get_neighbors": "read",
    # memory
    "save_fact": "write",
    "mark_consolidated": "idempotent",
    "invalidate_fact": "idempotent",
    "purge_messages": "idempotent",
    "get_unconsolidated_messages": "read",
    "get_facts": "read",
    "list_messages": "read",
    # jobs
    "claim_job": "write",
    "fail_job": "write",
    "enqueue_job": "write",
    "complete_job": "idempotent",
    "requeue_stale_jobs": "idempotent",
    "job_stats": "read",
    # JSON
    "save_json": "idempotent",
    "load_json": "read",
    # checkpoints
    "put_checkpoint": "idempotent",
    "put_checkpoint_writes": "idempotent",
    "delete_checkpoint_thread": "idempotent",
    "get_checkpoint": "read",
    "list_checkpoints": "read",
    # code edit records
    "record_code_edit": "write",
    "mark_code_edit_undone": "write",
    "purge_code_edits": "idempotent",
    "get_code_edit": "read",
    "list_code_edits": "read",
    # state
    "create_session": "write",
    "create_run": "write",
    "update_session": "idempotent",
    "commit_run_state": "idempotent",
    "get_session": "read",
    "list_sessions": "read",
    "get_run": "read",
    "list_runs": "read",
    "read_run_events": "read",
    # AST
    "save_ast": "idempotent",
    "delete_ast": "idempotent",
    "get_ast": "read",
    "list_ast_errors": "read",
    # admin
    "health": "read",
    "backup": "write",
}

# A "write" method that is safe to resend when the named argument is given.
IDEMPOTENT_WHEN: dict[str, str] = {"enqueue_job": "dedupe_key"}
