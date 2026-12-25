from api.fleet_capacity import fleet_capacity_preview


def sample(host, shard, *, strategies=0, cpu=15, available=80, observed=1_000):
    return {
        "worker": host,
        "shard": shard,
        "timestamp": observed,
        "strategy_instances": strategies,
        "host_cpu_percent": cpu,
        "host_memory_total_bytes": 100,
        "host_memory_available_bytes": available,
    }


def test_capacity_counts_worker_hosts_and_estimates_only_scale_out():
    samples = [sample("hub", 0, strategies=5), sample("hub", 1, strategies=8)]
    decision = fleet_capacity_preview(samples, 1_020, 10)
    assert decision["hosts_reporting"] == 1
    assert decision["additional_hosts_estimate"] == 1
    assert decision["scale_in_requires_exchange_reconciliation"] is True
    assert (
        fleet_capacity_preview([sample("hub", 0, cpu=95)], 1_020, 10)[
            "additional_hosts_estimate"
        ]
        == 0
    )


def test_capacity_treats_stale_samples_as_unknown_and_sees_ram_pressure():
    samples = [sample("hub", 0, strategies=2, available=10)]
    assert fleet_capacity_preview(samples, 1_020, 10)["additional_hosts_estimate"] == 1
    assert fleet_capacity_preview(samples, 1_300, 10)["state"] == "unknown"
    assert fleet_capacity_preview(samples, 1_020, 0)["state"] == "disabled"
