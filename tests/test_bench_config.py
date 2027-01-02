import json

from vazir.core.config import VazirConfig, _apply_cli_dict, save_cli_config


def test_bench_config_round_trip(tmp_path):
    cfg = VazirConfig()
    cfg.bench.suite = "prompt-check"
    cfg.bench.task_timeout_sec = 60
    path = save_cli_config(cfg, tmp_path)
    loaded = VazirConfig()
    _apply_cli_dict(loaded, json.loads(path.read_text(encoding="utf-8")))
    assert loaded.bench == cfg.bench
