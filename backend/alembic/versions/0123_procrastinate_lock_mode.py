"""Bring the job queue's schema to procrastinate 3.12.

procrastinate 3.12 adds a lock mode to each job, defers through new functions
that carry it, indexes the lock its job fetch looks up, and fails a running job
whose retry finds its queueing lock taken. Its own SQL migrations never run
here, because Alembic owns the queue schema.

Workers and API processes of the previous release keep running during the
upgrade. They fetch and retry through the two functions replaced here, whose
signatures are unchanged, and a job they queue gets the default lock mode,
which behaves as before. They queue jobs through
``procrastinate_defer_jobs_v1``, its ``procrastinate_job_to_defer_v1`` type and
``procrastinate_defer_periodic_job_v2``, which stay as they are. A later minor
release drops those three.

A fetch of that release which waited for the new column's table lock would get
a wider row than its plan expects, and its worker would exit. So the upgrade
first installs an interim fetch function that finds no job instead of waiting.
A failed run can leave it behind: it also works on the schema before this one.

Revision ID: 0123_procrastinate_lock_mode
Revises: 0122_map_manifest_keys_per_tenant
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0123_procrastinate_lock_mode"
down_revision: Union[str, None] = "0122_map_manifest_keys_per_tenant"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The function bodies are procrastinate's own text. A test compares the migrated
# schema with the installed package's schema.sql.
_DEFER_JOBS_V2 = """
CREATE FUNCTION catalog.procrastinate_defer_jobs_v2(
    jobs catalog.procrastinate_job_to_defer_v2[]
)
    RETURNS bigint[]
    LANGUAGE plpgsql
AS $$
DECLARE
    job_ids bigint[];
BEGIN
    WITH inserted_jobs AS (
        INSERT INTO procrastinate_jobs (queue_name, task_name, priority, lock, lock_mode, queueing_lock, args, scheduled_at)
        SELECT (job).queue_name,
               (job).task_name,
               (job).priority,
               (job).lock,
               COALESCE((job).lock_mode, 'ordered'),
               (job).queueing_lock,
               (job).args,
               (job).scheduled_at
        FROM unnest(jobs) AS job
        RETURNING id
    )
    SELECT array_agg(id) FROM inserted_jobs INTO job_ids;

    RETURN job_ids;
END;
$$;
"""

_DEFER_PERIODIC_JOB_V3 = """
CREATE FUNCTION catalog.procrastinate_defer_periodic_job_v3(
    _queue_name character varying,
    _lock character varying,
    _lock_mode catalog.procrastinate_lock_mode,
    _queueing_lock character varying,
    _task_name character varying,
    _priority integer,
    _periodic_id character varying,
    _defer_timestamp bigint,
    _args jsonb
)
    RETURNS bigint
    LANGUAGE plpgsql
AS $$
DECLARE
	_job_id bigint;
	_defer_id bigint;
BEGIN
    INSERT
        INTO procrastinate_periodic_defers (task_name, periodic_id, defer_timestamp)
        VALUES (_task_name, _periodic_id, _defer_timestamp)
        ON CONFLICT DO NOTHING
        RETURNING id into _defer_id;

    IF _defer_id IS NULL THEN
        RETURN NULL;
    END IF;

    UPDATE procrastinate_periodic_defers
        SET job_id = (
            SELECT COALESCE((
                SELECT unnest(procrastinate_defer_jobs_v2(
                    ARRAY[
                        ROW(
                            _queue_name,
                            _task_name,
                            _priority,
                            _lock,
                            _queueing_lock,
                            _args,
                            NULL::timestamptz,
                            COALESCE(_lock_mode, 'ordered')
                        )
                    ]::procrastinate_job_to_defer_v2[]
                ))
            ), NULL)
        )
        WHERE id = _defer_id
        RETURNING job_id INTO _job_id;

    DELETE
        FROM procrastinate_periodic_defers
        USING (
            SELECT id
            FROM procrastinate_periodic_defers
            WHERE procrastinate_periodic_defers.task_name = _task_name
            AND procrastinate_periodic_defers.periodic_id = _periodic_id
            AND procrastinate_periodic_defers.defer_timestamp < _defer_timestamp
            ORDER BY id
            FOR UPDATE
        ) to_delete
        WHERE procrastinate_periodic_defers.id = to_delete.id;

    RETURN _job_id;
END;
$$;
"""

_FETCH_JOB_WITH_LOCK_MODE = """
CREATE OR REPLACE FUNCTION catalog.procrastinate_fetch_job_v2(
    target_queue_names character varying[],
    p_worker_id bigint
)
    RETURNS catalog.procrastinate_jobs
    LANGUAGE plpgsql
AS $$
DECLARE
	found_jobs procrastinate_jobs;
BEGIN
    WITH candidate AS (
        SELECT jobs.*
            FROM procrastinate_jobs AS jobs
            WHERE
                -- reject the job if its lock has earlier or higher priority jobs.
                -- Jobs without a lock are accepted before the subquery is considered:
                -- keeping "jobs.lock IS NOT NULL" inside the subquery lets Postgres
                -- plan a nested loop that scans every other job for each NULL-lock job.
                (
                    jobs.lock IS NULL
                    OR NOT EXISTS (
                        SELECT 1
                            FROM procrastinate_jobs AS other_jobs
                            WHERE
                                other_jobs.lock = jobs.lock
                                AND (
                                    -- job with same lock is already running
                                    other_jobs.status = 'doing'
                                    OR
                                    -- job with same lock is waiting and has higher priority (or same priority but was queued first).
                                    -- A waiting 'mutex' job only counts once it is due, so a job scheduled for later steps
                                    -- aside; an 'ordered' job always counts, which keeps the jobs sharing its lock in order.
                                    -- Workers fetching as a 'mutex' job becomes due can disagree on this, as now() differs
                                    -- per transaction, and pick two jobs sharing a lock: procrastinate_jobs_lock_idx_v1
                                    -- then refuses the second one, which the caller treats as finding no job.
                                    (
                                        other_jobs.status = 'todo'
                                        AND (
                                            other_jobs.lock_mode = 'ordered'
                                            OR other_jobs.scheduled_at IS NULL
                                            OR other_jobs.scheduled_at <= now()
                                        )
                                        AND (
                                            other_jobs.priority > jobs.priority
                                            OR (
                                            other_jobs.priority = jobs.priority
                                            AND other_jobs.id < jobs.id
                                            )
                                        )
                                    )
                                )
                    )
                )
                AND jobs.status = 'todo'
                AND (target_queue_names IS NULL OR jobs.queue_name = ANY( target_queue_names ))
                AND (jobs.scheduled_at IS NULL OR jobs.scheduled_at <= now())
            ORDER BY jobs.priority DESC, jobs.id ASC LIMIT 1
            FOR UPDATE OF jobs SKIP LOCKED
    )
    UPDATE procrastinate_jobs
        SET status = 'doing', worker_id = p_worker_id
        FROM candidate
        WHERE procrastinate_jobs.id = candidate.id
        RETURNING procrastinate_jobs.* INTO found_jobs;

 RETURN found_jobs;
END;
$$;
"""

_RETRY_JOB_FAILS_ON_TAKEN_QUEUEING_LOCK = """
CREATE OR REPLACE FUNCTION catalog.procrastinate_retry_job_v2(
    job_id bigint,
    retry_at timestamp with time zone,
    new_priority integer,
    new_queue_name character varying,
    new_lock character varying
) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    _job_id bigint;
    _abort_requested boolean;
    _current_status procrastinate_job_status;
BEGIN
    SELECT status, abort_requested FROM procrastinate_jobs
    WHERE id = job_id AND status IN ('doing', 'failed')
    FOR UPDATE
    INTO _current_status, _abort_requested;
    IF _current_status = 'doing' AND _abort_requested THEN
        UPDATE procrastinate_jobs
        SET status = 'failed'::procrastinate_job_status
        WHERE id = job_id AND status = 'doing'
        RETURNING id INTO _job_id;
    ELSE
        BEGIN
            UPDATE procrastinate_jobs
            SET status = 'todo'::procrastinate_job_status,
                attempts = attempts + 1,
                scheduled_at = retry_at,
                priority = COALESCE(new_priority, priority),
                queue_name = COALESCE(new_queue_name, queue_name),
                lock = COALESCE(new_lock, lock)
            WHERE id = job_id AND status IN ('doing', 'failed')
            RETURNING id INTO _job_id;
        EXCEPTION WHEN unique_violation THEN
            -- Another job with the same queueing lock is already waiting in "todo",
            -- and it will do the same work. A "doing" job that cannot be retried
            -- is closed as failed, otherwise it would keep its lock forever.
            -- A "failed" job holds no lock, so the error is raised as before.
            IF _current_status IS DISTINCT FROM 'doing' THEN
                RAISE;
            END IF;
            UPDATE procrastinate_jobs
            SET status = 'failed'::procrastinate_job_status,
                attempts = attempts + 1
            WHERE id = job_id AND status = 'doing'
            RETURNING id INTO _job_id;
        END;
    END IF;

    IF _job_id IS NULL THEN
        RAISE 'Job was not found or has an invalid status to retry (job id: %)', job_id;
    END IF;

END;
$$;
"""

_FETCH_JOB_WITHOUT_LOCK_MODE = """
CREATE OR REPLACE FUNCTION catalog.procrastinate_fetch_job_v2(target_queue_names character varying[], p_worker_id bigint) RETURNS catalog.procrastinate_jobs
    LANGUAGE plpgsql
    AS $$
DECLARE
	found_jobs procrastinate_jobs;
BEGIN
    WITH candidate AS (
        SELECT jobs.*
            FROM procrastinate_jobs AS jobs
            WHERE
                -- reject the job if its lock has earlier or higher priority jobs.
                -- Jobs without a lock are accepted before the subquery is considered:
                -- keeping "jobs.lock IS NOT NULL" inside the subquery lets Postgres
                -- plan a nested loop that scans every other job for each NULL-lock job.
                (
                    jobs.lock IS NULL
                    OR NOT EXISTS (
                        SELECT 1
                            FROM procrastinate_jobs AS other_jobs
                            WHERE
                                other_jobs.lock = jobs.lock
                                AND (
                                    -- job with same lock is already running
                                    other_jobs.status = 'doing'
                                    OR
                                    -- job with same lock is waiting and has higher priority (or same priority but was queued first)
                                    (
                                        other_jobs.status = 'todo'
                                        AND (
                                            other_jobs.priority > jobs.priority
                                            OR (
                                            other_jobs.priority = jobs.priority
                                            AND other_jobs.id < jobs.id
                                            )
                                        )
                                    )
                                )
                    )
                )
                AND jobs.status = 'todo'
                AND (target_queue_names IS NULL OR jobs.queue_name = ANY( target_queue_names ))
                AND (jobs.scheduled_at IS NULL OR jobs.scheduled_at <= now())
            ORDER BY jobs.priority DESC, jobs.id ASC LIMIT 1
            FOR UPDATE OF jobs SKIP LOCKED
    )
    UPDATE procrastinate_jobs
        SET status = 'doing', worker_id = p_worker_id
        FROM candidate
        WHERE procrastinate_jobs.id = candidate.id
        RETURNING procrastinate_jobs.* INTO found_jobs;

 RETURN found_jobs;
END;
$$;
"""

# The guard holds the table lock to the end of the fetch's transaction, so the
# column can't arrive during a fetch. If it arrived just before the lock was
# granted, the caller's plan can still be the old one.
_FETCH_JOB_INTERIM = _FETCH_JOB_WITHOUT_LOCK_MODE.replace(
    "\nBEGIN\n",
    """
BEGIN
    BEGIN
        LOCK TABLE procrastinate_jobs IN ROW EXCLUSIVE MODE NOWAIT;
    EXCEPTION WHEN lock_not_available THEN
        RETURN found_jobs;
    END;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_attribute
        WHERE attrelid = 'procrastinate_jobs'::regclass
          AND attname = 'lock_mode'
          AND NOT attisdropped
    ) THEN
        RETURN found_jobs;
    END IF;

""",
    1,
)

_RETRY_JOB_RAISES_ON_TAKEN_QUEUEING_LOCK = """
CREATE OR REPLACE FUNCTION catalog.procrastinate_retry_job_v2(job_id bigint, retry_at timestamp with time zone, new_priority integer, new_queue_name character varying, new_lock character varying) RETURNS void
    LANGUAGE plpgsql
    AS $$
DECLARE
    _job_id bigint;
    _abort_requested boolean;
    _current_status procrastinate_job_status;
BEGIN
    SELECT status, abort_requested FROM procrastinate_jobs
    WHERE id = job_id AND status IN ('doing', 'failed')
    FOR UPDATE
    INTO _current_status, _abort_requested;
    IF _current_status = 'doing' AND _abort_requested THEN
        UPDATE procrastinate_jobs
        SET status = 'failed'::procrastinate_job_status
        WHERE id = job_id AND status = 'doing'
        RETURNING id INTO _job_id;
    ELSE
        UPDATE procrastinate_jobs
        SET status = 'todo'::procrastinate_job_status,
            attempts = attempts + 1,
            scheduled_at = retry_at,
            priority = COALESCE(new_priority, priority),
            queue_name = COALESCE(new_queue_name, queue_name),
            lock = COALESCE(new_lock, lock)
        WHERE id = job_id AND status IN ('doing', 'failed')
        RETURNING id INTO _job_id;
    END IF;

    IF _job_id IS NULL THEN
        RAISE 'Job was not found or has an invalid status to retry (job id: %)', job_id;
    END IF;

END;
$$;
"""


def _create_functions(*statements: str) -> None:
    # PL/pgSQL resolves the types a body declares when the function is created,
    # so the queue's schema is on the search_path for it.
    op.execute("SET search_path TO catalog, public")
    for statement in statements:
        op.execute(statement)
    op.execute("RESET search_path")


def upgrade() -> None:
    # These steps go first, so everything after them commits together with the
    # version stamp and a failed run can simply be repeated.
    with op.get_context().autocommit_block():
        # Before the index build, which waits out any fetch still running the
        # function this replaces; a valid index on a repeated run means an
        # earlier run did both. A worker that opened its transaction before this
        # and sends its fetch only after the index swap can still run the old
        # function. If it then meets the column's lock it exits, and stays down
        # until it is upgraded, because its release refuses to start on this
        # schema. Closing that would mean waiting for every open transaction on
        # the server.
        _create_functions(_FETCH_JOB_INTERIM)
        usable = op.get_bind().scalar(
            sa.text("""
                SELECT indisvalid AND indisready
                FROM pg_catalog.pg_index
                WHERE indexrelid = to_regclass(
                          'catalog.procrastinate_jobs_todo_doing_lock_idx_v1')
                  AND indrelid = 'catalog.procrastinate_jobs'::regclass
            """)
        )
        # An interrupted concurrent build can leave an invalid index
        # that CREATE INDEX IF NOT EXISTS would silently skip on retry.
        if usable is False:
            op.execute(
                "DROP INDEX CONCURRENTLY "
                "catalog.procrastinate_jobs_todo_doing_lock_idx_v1"
            )
        if not usable:
            op.execute("""
                CREATE INDEX CONCURRENTLY procrastinate_jobs_todo_doing_lock_idx_v1
                ON catalog.procrastinate_jobs (lock)
                WHERE status = ANY (ARRAY[
                    'todo'::catalog.procrastinate_job_status,
                    'doing'::catalog.procrastinate_job_status
                ])
            """)
        op.execute(
            "DROP INDEX CONCURRENTLY IF EXISTS "
            "catalog.procrastinate_jobs_id_lock_idx_v1"
        )

    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "CREATE TYPE catalog.procrastinate_lock_mode AS ENUM ('ordered', 'mutex')"
    )
    op.execute("""
        ALTER TABLE catalog.procrastinate_jobs
        ADD COLUMN lock_mode catalog.procrastinate_lock_mode
        DEFAULT 'ordered' NOT NULL
    """)
    op.execute("""
        CREATE TYPE catalog.procrastinate_job_to_defer_v2 AS (
            queue_name character varying,
            task_name character varying,
            priority integer,
            lock text,
            queueing_lock text,
            args jsonb,
            scheduled_at timestamp with time zone,
            lock_mode catalog.procrastinate_lock_mode
        )
    """)
    _create_functions(
        _DEFER_JOBS_V2,
        _DEFER_PERIODIC_JOB_V3,
        _FETCH_JOB_WITH_LOCK_MODE,
        _RETRY_JOB_FAILS_ON_TAKEN_QUEUEING_LOCK,
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _create_functions(
        _FETCH_JOB_WITHOUT_LOCK_MODE, _RETRY_JOB_RAISES_ON_TAKEN_QUEUEING_LOCK
    )
    op.execute("""
        DROP FUNCTION catalog.procrastinate_defer_periodic_job_v3(
            character varying, character varying, catalog.procrastinate_lock_mode,
            character varying, character varying, integer, character varying,
            bigint, jsonb
        )
    """)
    op.execute(
        "DROP FUNCTION catalog.procrastinate_defer_jobs_v2("
        "catalog.procrastinate_job_to_defer_v2[])"
    )
    op.execute("DROP TYPE catalog.procrastinate_job_to_defer_v2")
    op.execute("ALTER TABLE catalog.procrastinate_jobs DROP COLUMN lock_mode")
    op.execute("DROP TYPE catalog.procrastinate_lock_mode")
    op.execute("""
        CREATE INDEX procrastinate_jobs_id_lock_idx_v1
        ON catalog.procrastinate_jobs (id, lock)
        WHERE status = ANY (ARRAY[
            'todo'::catalog.procrastinate_job_status,
            'doing'::catalog.procrastinate_job_status
        ])
    """)
    op.execute("DROP INDEX catalog.procrastinate_jobs_todo_doing_lock_idx_v1")
