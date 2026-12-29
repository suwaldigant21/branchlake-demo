#!/usr/bin/env bash
set -euo pipefail
umask 077

workspace=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
runs="$workspace/.runs"
runtime="$workspace/.runtime/ubuntu"
pg_bin="/usr/lib/postgresql/18/bin"
if [[ -x "$runtime/usr/lib/postgresql/18/bin/postgres" ]]; then
    pg_bin="$runtime/usr/lib/postgresql/18/bin"
    export LD_LIBRARY_PATH="$runtime/usr/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi

primary_port=5540
replica_port=5541
branch_port=5542
branch_b_port=5543
run_large_benchmark=0
benchmark_rows=140000
benchmark_pairs=5
benchmark_min_pool=0

query() {
    local port=$1 statement=$2
    "$pg_bin/psql" -X -Aqt -v ON_ERROR_STOP=1 \
        -h "$run_dir/socket" -p "$port" -d postgres -c "$statement"
}

start_instance() {
    local instance=$1 port=$2 extra=${3:-}
    "$pg_bin/pg_ctl" -D "$run_dir/$instance/pgdata" \
        -l "$run_dir/$instance.log" -t 30 -w start \
        -o "-p $port -k '$run_dir/socket' -c listen_addresses='' -c unix_socket_permissions=0700 $extra"
}

start_isolated_branch() {
    local instance=$1 port=$2 data="$run_dir/$1/pgdata"
    if [[ -n $(find "$data/pg_replslot" -mindepth 1 -maxdepth 1 -print -quit) ]]; then
        printf 'Refusing to start %s with copied replication-slot state.\n' "$instance" >&2
        return 1
    fi
    start_instance "$instance" "$port" \
        '-c archive_mode=off -c archive_command= -c archive_library= -c restore_command= -c archive_cleanup_command= -c recovery_end_command= -c primary_conninfo= -c primary_slot_name= -c sync_replication_slots=off -c synchronized_standby_slots='
}

stop_instance() {
    local data="$run_dir/$1/pgdata"
    if "$pg_bin/pg_ctl" -D "$data" status >/dev/null 2>&1; then
        "$pg_bin/pg_ctl" -D "$data" -m fast -t 30 -w stop
    fi
}

stop_instances() {
    local failed=0
    stop_instance branch-b-reset || failed=1
    stop_instance branch-b || failed=1
    stop_instance branch || failed=1
    stop_instance replica || failed=1
    stop_instance primary || failed=1
    return "$failed"
}

assert_value() {
    local label=$1 expected=$2 actual=$3
    if [[ "$actual" != "$expected" ]]; then
        printf '%s: expected %s, got %s\n' "$label" "$expected" "$actual" >&2
        return 1
    fi
    printf '%s: %s\n' "$label" "$actual"
}

wait_for_seed() {
    local item=$1 deadline=$((SECONDS + 30)) actual
    while (( SECONDS < deadline )); do
        if actual=$(query "$replica_port" "SELECT count(*) FROM public.inventory WHERE id = $item" 2>/dev/null) && [[ "$actual" == 1 ]]; then
            return 0
        fi
        sleep 0.5
    done
    printf 'Replica did not replay inventory item %s within 30 seconds.\n' "$item" >&2
    return 1
}

save_replica_seed() {
    "$pg_bin/pg_basebackup" -h "$run_dir/socket" -p "$primary_port" \
        -D "$run_dir/replica/pgdata" -R -X stream --checkpoint=fast --progress -w
    start_instance replica "$replica_port"
    wait_for_seed 1
    assert_value 'Replica before snapshot is in recovery' t "$(query "$replica_port" 'SELECT pg_is_in_recovery()')"
    if (( run_large_benchmark )); then
        assert_value 'Synthetic rows on the replica' "$benchmark_rows" "$(query "$replica_port" 'SELECT count(*) FROM public.bench_records')"
    fi
    stop_instance replica
    if [[ $mode == zfs ]]; then
        sudo -n zfs snapshot "$pool/replica@seed"
    else
        cp -a --reflink=never -- "$run_dir/replica" "$run_dir/snapshot"
    fi
}

run_large_trials() {
    stop_instance primary
    cd -- "$workspace"
    uv run --locked benchmark.py "$run_dir" --pairs "$benchmark_pairs" --batch-rows 20000 --min-pool-gib "$benchmark_min_pool"
}

resume_large_benchmark() {
    local pool mode=zfs run_large_benchmark=1 replica_source
    pool=$(run_zfs_pool)
    if [[ -f "$run_dir/benchmark-scale" ]]; then
        local benchmark_rows=920000 benchmark_pairs=10 benchmark_min_pool=25
    fi
    replica_source=$(findmnt --first-only -n -o SOURCE -T "$run_dir/replica")
    assert_value 'Replica ZFS mount' "$pool/replica" "$replica_source"
    command -v uv >/dev/null
    sudo -v
    if ! zfs list -H -t snapshot -o name "$pool/replica@seed" >/dev/null 2>&1; then
        if [[ -e "$run_dir/replica/pgdata" ]] && [[ -n $(find "$run_dir/replica/pgdata" -mindepth 1 -maxdepth 1 -print -quit) ]]; then
            printf 'Replica backup target contains data. Inspect %s before resuming.\n' "$run_dir/replica/pgdata" >&2
            return 1
        fi
        if "$pg_bin/pg_ctl" -D "$run_dir/primary/pgdata" status >/dev/null 2>&1; then
            printf 'The seed primary is still running. Wait for the original command to exit.\n' >&2
            return 1
        fi
        trap 'stop_instance replica; stop_instance primary' EXIT
        start_instance primary "$primary_port" '-c wal_keep_size=256MB'
        assert_value 'Existing synthetic rows on the primary' "$benchmark_rows" "$(query "$primary_port" 'SELECT count(*) FROM public.bench_records')"
        save_replica_seed
    else
        printf 'Using the existing snapshot %s/replica@seed.\n' "$pool"
    fi
    run_large_trials
}

open_existing_run() {
    run_dir=$(realpath -e -- "$1")
    if [[ $(dirname -- "$run_dir") != "$runs" || $(basename -- "$run_dir") != run.* || ! -f "$run_dir/mode" ]]; then
        printf 'Expected a run created by this script under %s.\n' "$runs" >&2
        exit 1
    fi
}

print_status() {
    local label=$1 port=$2
    printf '%s\n' "$label"
    query "$port" "SELECT 'in_recovery=' || pg_is_in_recovery(), 'item_1_quantity=' || (SELECT quantity FROM public.inventory WHERE id = 1), 'post_snapshot_item_count=' || (SELECT count(*) FROM public.inventory WHERE id = 2);"
}

run_zfs_pool() {
    local pool
    if [[ $(<"$run_dir/mode") != zfs || ! -f "$run_dir/pool-name" ]]; then
        printf 'Expected a ZFS run with a saved pool name under %s.\n' "$run_dir" >&2
        return 1
    fi
    pool=$(<"$run_dir/pool-name")
    if [[ $pool != "branchlake_${run_dir##*.}" ]]; then
        printf 'The saved pool name does not match run %s.\n' "${run_dir##*/}" >&2
        return 1
    fi
    printf '%s\n' "$pool"
}

verify_branch_b_clone() {
    local instance=$1 pool origin mounted data="$run_dir/$1/pgdata"
    pool=$(run_zfs_pool) || return 1
    origin=$(zfs get -H -o value origin "$pool/$instance") || return 1
    assert_value "$instance ZFS clone origin" "$pool/replica@seed" "$origin" || return 1
    if [[ ! -O "$data" ]]; then
        printf 'Expected a data directory owned by your user at %s.\n' "$data" >&2
        return 1
    fi
    mounted=$(findmnt --first-only -n -o SOURCE -T "$data") || return 1
    assert_value "$instance ZFS mount" "$pool/$instance" "$mounted"
}

prepare_branch_b_clones() {
    local pool snapshot mounted instance
    pool=$(run_zfs_pool) || return 1
    mounted=$(findmnt --first-only -n -o SOURCE -T "$run_dir/replica/pgdata") || return 1
    assert_value 'Replica ZFS mount' "$pool/replica" "$mounted" || return 1
    snapshot=$(zfs list -H -t snapshot -o name "$pool/replica@seed") || return 1
    assert_value 'Replica seed snapshot' "$pool/replica@seed" "$snapshot" || return 1

    for instance in branch-b branch-b-reset; do
        if ! zfs list -H -t filesystem -o name "$pool/$instance" >/dev/null 2>&1; then
            sudo zfs clone -o "mountpoint=$run_dir/$instance" "$snapshot" "$pool/$instance" || return 1
        fi
        verify_branch_b_clone "$instance" || return 1
    done
}

start_branch_b_clone() {
    local instance=$1 data="$run_dir/$1/pgdata" active_data in_recovery
    if ! "$pg_bin/pg_ctl" -D "$data" status >/dev/null 2>&1; then
        if [[ -f "$data/standby.signal" ]]; then
            # Remove the upstream connection saved in this demo's seed snapshot.
            : > "$data/postgresql.auto.conf" || return 1
        fi
        start_isolated_branch "$instance" "$branch_b_port" || return 1
    fi
    active_data=$(query "$branch_b_port" 'SHOW data_directory') || return 1
    assert_value 'Branch B data directory' "$data" "$active_data" || return 1
    in_recovery=$(query "$branch_b_port" 'SELECT pg_is_in_recovery()') || return 1
    if [[ $in_recovery == t ]]; then
        "$pg_bin/pg_ctl" -D "$data" -t 30 -w promote || return 1
    fi
    in_recovery=$(query "$branch_b_port" 'SELECT pg_is_in_recovery()') || return 1
    assert_value 'Branch B in recovery' f "$in_recovery"
}

reset_branch_b() {
    local active_data
    verify_branch_b_clone branch-b-reset || return 1
    active_data=$(query "$branch_b_port" 'SHOW data_directory') || return 1
    if [[ $active_data == "$run_dir/branch-b-reset/pgdata" ]]; then
        printf 'Branch B is already serving from its reset clone.\n'
        return 0
    fi
    if [[ $active_data != "$run_dir/branch-b/pgdata" || ! -f "$run_dir/branch-b-reset/pgdata/standby.signal" ]]; then
        printf 'Reset requires the original branch B to be running and a fresh reset clone.\n' >&2
        return 1
    fi
    stop_instance branch-b || return 1
    if ! start_branch_b_clone branch-b-reset; then
        stop_instance branch-b-reset || return 1
        start_branch_b_clone branch-b || return 1
        printf 'Reset failed. The original branch B is back online.\n' >&2
        return 1
    fi
    printf 'Branch B now serves from the reset clone. Prior data: %s/branch-b\n' "$run_dir"
}

if [[ ! -x "$pg_bin/postgres" ]] || [[ $("$pg_bin/postgres" --version) != 'postgres (PostgreSQL) 18.'* ]]; then
    printf 'PostgreSQL 18 binaries are required. See README.md.\n' >&2
    exit 1
fi

case ${1:-} in
    status|stop|prepare-branch-b|start-branch-b|reset-branch-b|resume-large)
        if [[ $# != 2 ]]; then
            printf 'Usage: %s %s RUN_DIRECTORY\n' "$0" "$1" >&2
            exit 2
        fi
        open_existing_run "$2"
        case $1 in
            stop) stop_instances ;;
            status)
                printf 'Snapshot method: %s\n' "$(<"$run_dir/mode")"
                print_status 'Primary' "$primary_port"
                print_status 'Replica' "$replica_port"
                print_status 'Branch A' "$branch_port"
                if [[ -S "$run_dir/socket/.s.PGSQL.$branch_b_port" ]]; then
                    print_status 'Branch B' "$branch_b_port"
                fi
                ;;
            prepare-branch-b) prepare_branch_b_clones ;;
            start-branch-b)
                verify_branch_b_clone branch-b
                start_branch_b_clone branch-b
                ;;
            reset-branch-b) reset_branch_b ;;
            resume-large) resume_large_benchmark ;;
        esac
        exit
        ;;
    copy|zfs) mode=$1 ;;
    benchmark-large)
        mode=zfs
        run_large_benchmark=1
        command -v uv >/dev/null
        ;;
    benchmark-1g)
        if [[ $# != 2 ]]; then
            printf 'Usage: %s benchmark-1g BACKING_DIRECTORY\n' "$0" >&2
            exit 2
        fi
        mode=zfs
        run_large_benchmark=1
        benchmark_rows=920000
        benchmark_pairs=10
        benchmark_min_pool=25
        backing_root=$(realpath -e -- "$2")
        command -v uv >/dev/null
        if [[ ! -d "$backing_root" || ! -w "$backing_root" ]] || (( $(df -B1 --output=avail -- "$backing_root" | tail -1) < 29 * 1024**3 )); then
            printf 'Choose a writable backing directory with at least 29 GiB free.\n' >&2
            exit 1
        fi
        ;;
    *)
        printf 'Usage: %s copy|zfs|benchmark-large|benchmark-1g BACKING_DIRECTORY|resume-large RUN_DIRECTORY|status RUN_DIRECTORY|stop RUN_DIRECTORY|prepare-branch-b RUN_DIRECTORY|start-branch-b RUN_DIRECTORY|reset-branch-b RUN_DIRECTORY\n' "$0" >&2
        exit 2
        ;;
esac

if (( EUID == 0 )); then
    printf 'Run this script as your normal Ubuntu user. ZFS setup calls sudo when needed.\n' >&2
    exit 1
fi

if [[ $mode == zfs ]]; then
    command -v zpool >/dev/null
    command -v zfs >/dev/null
    sudo -v
    sudo modprobe zfs
fi

mkdir -p -- "$runs"
run_dir=$(mktemp -d "$runs/run.XXXXXXXX")
printf '%s\n' "$mode" > "$run_dir/mode"
mkdir -- "$run_dir/socket"
if [[ -n ${backing_root:-} ]]; then
    backing_run=$(mktemp -d "$backing_root/branchlake.XXXXXXXX")
    mkdir -- "$backing_run/primary"
    ln -s -- "$backing_run/primary" "$run_dir/primary"
    printf '1g\n' > "$run_dir/benchmark-scale"
else
    mkdir -- "$run_dir/primary"
fi
if (( ${#run_dir} + 22 >= 108 )) || [[ $run_dir == *"'"* ]]; then
    printf 'Move the demo to a shorter path without apostrophes so PostgreSQL can use its Unix socket.\n' >&2
    exit 1
fi

on_exit() {
    local result=$?
    if (( result != 0 )); then
        stop_instances || true
        printf 'Demo stopped after an error. Logs and data are in %s.\n' "$run_dir" >&2
    fi
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
printf 'Demo run: %s (%s)\n' "$run_dir" "$mode"

if [[ $mode == zfs ]]; then
    pool="branchlake_${run_dir##*.}"
    backing_file="${backing_run:-$run_dir}/pool.img"
    pool_size=4G
    if [[ -n ${backing_run:-} ]]; then pool_size=28G; fi
    truncate -s "$pool_size" -- "$backing_file"
    printf '%s\n' "$backing_file" > "$run_dir/backing-file"
    sudo zpool create -o cachefile=none -O mountpoint=none "$pool" "$backing_file"
    printf '%s\n' "$pool" > "$run_dir/pool-name"
    sudo zfs create -o "mountpoint=$run_dir/replica" "$pool/replica"
    sudo chown -- "$(id -u):$(id -g)" "$run_dir/replica"
else
    mkdir -- "$run_dir/replica"
fi

"$pg_bin/initdb" -D "$run_dir/primary/pgdata" --locale=C --encoding=UTF8 \
    --auth-local=peer --auth-host=scram-sha-256 > "$run_dir/initdb.log"
if (( run_large_benchmark )); then
    start_instance primary "$primary_port" '-c wal_keep_size=256MB'
else
    start_instance primary "$primary_port"
fi
query "$primary_port" 'CREATE TABLE public.inventory (id integer PRIMARY KEY, quantity integer NOT NULL); INSERT INTO public.inventory VALUES (1, 100);'
if (( run_large_benchmark )); then
    printf 'Seeding %s synthetic records.\n' "$benchmark_rows"
    "$pg_bin/psql" -X -v ON_ERROR_STOP=1 -h "$run_dir/socket" -p "$primary_port" \
        -d postgres -v "seed_rows=$benchmark_rows" -f "$workspace/seed_benchmark.sql"
fi
save_replica_seed
if (( run_large_benchmark )); then
    run_large_trials
    exit
fi
start_instance replica "$replica_port"

if [[ $mode == zfs ]]; then
    sudo zfs clone -o "mountpoint=$run_dir/branch" "$pool/replica@seed" "$pool/branch"
    assert_value 'ZFS clone origin' "$pool/replica@seed" "$(sudo zfs get -H -o value origin "$pool/branch")"
else
    cp -a --reflink=never -- "$run_dir/snapshot" "$run_dir/branch"
fi

# In this new demo cluster, the only active auto.conf setting is the
# upstream connection written by pg_basebackup -R. Keep standby.signal.
: > "$run_dir/branch/pgdata/postgresql.auto.conf"
start_isolated_branch branch "$branch_port"
assert_value 'Branch before promotion is in recovery' t "$(query "$branch_port" 'SELECT pg_is_in_recovery()')"
"$pg_bin/pg_ctl" -D "$run_dir/branch/pgdata" -t 30 -w promote
assert_value 'Branch after promotion is in recovery' f "$(query "$branch_port" 'SELECT pg_is_in_recovery()')"

query "$branch_port" 'UPDATE public.inventory SET quantity = 120 WHERE id = 1;'
assert_value 'Writable branch item 1 quantity' 120 "$(query "$branch_port" 'SELECT quantity FROM public.inventory WHERE id = 1')"
assert_value 'Primary item 1 quantity' 100 "$(query "$primary_port" 'SELECT quantity FROM public.inventory WHERE id = 1')"
assert_value 'Replica item 1 quantity' 100 "$(query "$replica_port" 'SELECT quantity FROM public.inventory WHERE id = 1')"

query "$primary_port" 'INSERT INTO public.inventory VALUES (2, 50);'
wait_for_seed 2
assert_value 'Replica post-snapshot item count' 1 "$(query "$replica_port" 'SELECT count(*) FROM public.inventory WHERE id = 2')"
assert_value 'Branch post-snapshot item count' 0 "$(query "$branch_port" 'SELECT count(*) FROM public.inventory WHERE id = 2')"
assert_value 'Primary streaming standby connections' 1 "$(query "$primary_port" "SELECT count(*) FROM pg_stat_replication WHERE state = 'streaming'")"

printf '\nDemo verified. PostgreSQL is running on private Unix sockets.\n'
printf 'Check: %q status %q\n' "$workspace/demo.sh" "$run_dir"
printf 'Stop:  %q stop %q\n' "$workspace/demo.sh" "$run_dir"
