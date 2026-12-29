\if :{?seed_rows}
\else
\set seed_rows 140000
\endif

CREATE TABLE public.bench_records (
    id integer PRIMARY KEY,
    revision integer NOT NULL DEFAULT 0,
    payload text NOT NULL
);

INSERT INTO public.bench_records (id, payload)
SELECT id, (
    SELECT string_agg(md5(id::text || ':' || part::text), '' ORDER BY part)
    FROM generate_series(1, 32) AS chunks(part)
)
FROM generate_series(1, :seed_rows) AS records(id);

ANALYZE public.bench_records;
