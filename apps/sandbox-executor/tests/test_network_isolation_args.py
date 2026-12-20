from sandbox_executor.launcher.mounts import BLOCKED_METADATA_HOSTS, SINKHOLE_IP, build_network_isolation_args


def _add_host_pairs(args: list[str]) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for index, token in enumerate(args):
        if token == "--add-host" and index + 1 < len(args):
            host, _, address = args[index + 1].partition(":")
            pairs[host] = address
    return pairs


def test_every_blocked_metadata_host_is_sinkholed_by_an_add_host_pair() -> None:
    pairs = _add_host_pairs(build_network_isolation_args())
    for host in BLOCKED_METADATA_HOSTS:
        assert pairs[host] == SINKHOLE_IP


def test_metadata_address_is_blocked_by_name_only() -> None:
    args = build_network_isolation_args()
    assert not any("169.254.169.254/32" in token for token in args)
    assert "--network" not in args


def test_token_reduce_drops_the_network_mode_but_keeps_the_sinkholes() -> None:
    args = build_network_isolation_args(token_reduce=True, network_mode="x")
    assert "--network" not in args
    pairs = _add_host_pairs(args)
    for host in BLOCKED_METADATA_HOSTS:
        assert pairs[host] == SINKHOLE_IP


def test_root_filesystem_stays_writable_until_home_writes_are_relocated() -> None:
    args = build_network_isolation_args()
    assert "--read-only" not in args
    assert "--cap-drop=ALL" in args
    assert "--security-opt=no-new-privileges" in args
