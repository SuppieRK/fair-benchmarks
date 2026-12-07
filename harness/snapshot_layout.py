"""Store the cycle's shared telemetry once in its immutable public snapshot."""

from copy import deepcopy


def host_slots(scenario):
    if "generator_host" in scenario:
        yield scenario, "generator_host"
    for result in scenario["adapters"].values():
        for record in (result, *result.get("launches", [])):
            for key in ("target", "generator_host"):
                if key in record:
                    yield record, key


def compact_cycle_snapshot(snapshot):
    cycle = snapshot.get("cycle") or {}
    if cycle.get("target_contract_version", 0) < 6:
        return
    inventories = []
    for scenario in snapshot["scenarios"].values():
        reference = scenario.pop("reference_path")
        if reference != cycle.setdefault("reference_path", reference):
            raise ValueError("Cycle calibration differs between workloads")
        for record, key in host_slots(scenario):
            host = record[key]
            if host not in inventories:
                inventories.append(host)
            record[key] = inventories.index(host)
    cycle["host_inventories"] = inventories


def expanded_cycle_snapshot(snapshot):
    cycle = snapshot.get("cycle") or {}
    if "host_inventories" not in cycle:
        return snapshot
    expanded = deepcopy(snapshot)
    cycle = expanded["cycle"]
    hosts = cycle.pop("host_inventories")
    reference = cycle.pop("reference_path")
    for scenario in expanded["scenarios"].values():
        scenario["reference_path"] = reference
        for record, key in host_slots(scenario):
            index = record[key]
            if type(index) is not int or not 0 <= index < len(hosts):
                raise ValueError("Invalid cycle host reference")
            record[key] = hosts[index]
    return expanded
