from pathlib import Path

import pytest
import yaml

from flowrig.config import (
    ConfigError,
    apply_sim_env,
    find_config_path,
    load_config,
    parse_config,
    save_config,
)

EXAMPLE = Path(__file__).parent.parent / "config" / "config.example.yaml"


def example_data() -> dict:
    return yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))


def test_example_loads_with_spec_defaults():
    cfg = load_config(EXAMPLE)
    assert cfg.mode == "sim"
    assert cfg.modbus_ai.raw_offset == 30000
    assert cfg.modbus_ai.raw_per_mA == 249
    assert cfg.modbus_ai.reads_per_sample == 5
    assert cfg.modbus_ai.register_address == 0
    assert [c.unit_id for c in cfg.channels.values()] == [1, 2, 3]
    assert cfg.channels["FT1"].max == 25
    assert cfg.temperature["TT2"].w1_id == "28-000000000002"
    assert cfg.alarms.wire_break_mA == 3.6
    assert cfg.retention.idle_days == 30


def test_omitted_sections_get_defaults():
    data = example_data()
    for key in ("serial", "modbus_ai", "display", "alarms", "retention", "sim"):
        del data[key]
    cfg = parse_config(data)
    assert cfg.serial.baudrate == 9600
    assert cfg.display.pressure_unit == "kgf/cm2"
    assert cfg.sim.wire_break == []


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda d: d.update(mode="test"), "mode"),
        (lambda d: d.pop("channels"), "channels: 필수 항목이 없습니다"),
        (lambda d: d["channels"]["PT1"].update(max=0), "max는 min보다 커야 합니다"),
        (lambda d: d["channels"]["PT2"].update(unit_id=1), "국번"),
        (lambda d: d["alarms"].update(temp_high_c="뜨거움"), "alarms.temp_high_c: 숫자여야 합니다"),
        (lambda d: d["serial"].update(baud=9600), "serial.baud: 알 수 없는 항목"),
        (lambda d: d["modbus_ai"].update(reads_per_sample=0), "1 이상이어야 합니다"),
        (lambda d: d["sim"].update(wire_break=["PT9"]), "PT9"),
        (lambda d: d["display"].update(pressure_unit="psi"), "display.pressure_unit"),
        (lambda d: d["channels"].pop("FT1"), "channels에는 PT1, PT2, FT1가 있어야"),
        (
            lambda d: d["channels"].update(XT1=dict(d["channels"]["PT1"], unit_id=9)),
            "CT1(전도도)만",
        ),
        (lambda d: d["temperature"].pop("TT2"), "temperature에는 TT1, TT2"),
        (lambda d: d["channels"]["PT1"].update(unit="psi"), "channels.PT1.unit"),
    ],
)
def test_invalid_values_are_reported(mutate, expected):
    data = example_data()
    mutate(data)
    with pytest.raises(ConfigError) as exc:
        parse_config(data)
    assert expected in str(exc.value)


def test_broken_yaml_and_wrong_shape(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("mode: [sim", encoding="utf-8")
    with pytest.raises(ConfigError, match="YAML"):
        load_config(bad)
    bad.write_text("- 1\n- 2\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="최상위"):
        load_config(bad)


def test_save_and_reload_round_trip(tmp_path):
    cfg = load_config(EXAMPLE)
    changed = cfg.model_copy(deep=True)
    changed.channels["PT1"].zero = 0.012
    target = tmp_path / "sub" / "config.yaml"
    save_config(changed, target)
    assert load_config(target) == changed
    assert "register: 0" in target.read_text(encoding="utf-8")
    assert "전단 압력" in target.read_text(encoding="utf-8")
    assert list(target.parent.iterdir()) == [target]  # 임시 파일이 남지 않는다


def test_find_config_path_order(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLOWRIG_CONFIG", raising=False)
    monkeypatch.setattr("flowrig.config.DEFAULT_PATHS", (Path("config/config.yaml"),))
    with pytest.raises(ConfigError, match="config.example.yaml"):
        find_config_path()

    (tmp_path / "config").mkdir()
    local = tmp_path / "config" / "config.yaml"
    local.write_text("x", encoding="utf-8")
    assert find_config_path() == Path("config/config.yaml")

    env_file = tmp_path / "env.yaml"
    env_file.write_text("x", encoding="utf-8")
    monkeypatch.setenv("FLOWRIG_CONFIG", str(env_file))
    assert find_config_path() == env_file

    arg_file = tmp_path / "arg.yaml"
    arg_file.write_text("x", encoding="utf-8")
    assert find_config_path(arg_file) == arg_file
    with pytest.raises(ConfigError, match="없습니다"):
        find_config_path(tmp_path / "missing.yaml")


def test_sim_env_overrides():
    cfg = load_config(EXAMPLE)
    assert apply_sim_env(cfg, {}) is cfg
    out = apply_sim_env(
        cfg,
        {
            "FLOWRIG_SIM_WIRE_BREAK": "PT1, FT1",
            "FLOWRIG_SIM_OVER_RANGE": "PT2",
            "FLOWRIG_SIM_NO_RESPONSE": "FT1",
            "FLOWRIG_SIM_TEMP_NO_RESPONSE": "TT2",
            "FLOWRIG_SIM_TEMP_SPIKE": "1",
            "FLOWRIG_SIM_FLOW_LOW": "true",
            "FLOWRIG_SIM_DP_HIGH": "0",
        },
    )
    assert out.sim.wire_break == ["PT1", "FT1"]
    assert out.sim.over_range == ["PT2"]
    assert out.sim.no_response == ["FT1"]
    assert out.sim.temp_no_response == ["TT2"]
    assert (out.sim.temp_spike, out.sim.flow_low, out.sim.dp_high) == (True, True, False)
    with pytest.raises(ConfigError, match="XX1"):
        apply_sim_env(cfg, {"FLOWRIG_SIM_WIRE_BREAK": "XX1"})
    with pytest.raises(ConfigError, match="TT9"):
        apply_sim_env(cfg, {"FLOWRIG_SIM_TEMP_NO_RESPONSE": "TT9"})


# --- 설치 수준 항목과 새 항목 --------------------------------------------------------------


def test_new_keys_have_safe_defaults_and_old_files_still_load():
    data = example_data()
    del data["security"]
    del data["server"]["allowed_hosts"]
    cfg = parse_config(data)  # 이 항목들이 없는 예전 설정 파일
    assert cfg.security.pin_hash == "" and cfg.server.allowed_hosts == []


def test_install_level_changes_are_detected():
    from flowrig.config import INSTALL_LEVEL_KEYS, install_level_changes, keep_install_level

    old = parse_config(example_data())
    assert install_level_changes(old, old.model_copy(deep=True)) == []
    data = example_data()
    data["alarms"]["temp_high_c"] = 50  # 작업자가 바꾸는 항목
    data["server"]["lan_access"] = True
    data["cloud"]["enabled"] = True
    data["update"]["auto"] = False
    assert install_level_changes(old, parse_config(data)) == []
    data["mode"] = "real"
    data["data_dir"] = "/somewhere/else"
    data["serial"]["port"] = "/dev/ttyUSB9"
    data["server"]["port"] = 9000
    data["server"]["allowed_hosts"] = ["rig.lan"]
    data["cloud"]["url"] = "https://other.example"
    data["cloud"]["key"] = "k"
    data["cloud"]["viewer_url"] = "https://viewer.example/"
    data["security"]["pin_hash"] = "x"
    data["sim"]["flow_low"] = True
    data["pump"] = {
        "enabled": True,
        "ieee_address": "0x00124b0000000001",
        "mqtt": {"port": 2883},
        "sim": {"dry_run": True},
        "stop_pressure_bar": 3.0,  # 작업자가 바꾸는 항목
    }
    new = parse_config(data)
    assert install_level_changes(old, new) == list(INSTALL_LEVEL_KEYS)
    merged = keep_install_level(old, new)
    assert install_level_changes(old, merged) == []
    assert merged.alarms.temp_high_c == 50 and merged.server.lan_access is True
    assert merged.pump.stop_pressure_bar == 3.0 and merged.pump.enabled is False


def test_calibration_changes_lists_what_moved():
    from flowrig.config import calibration_changes

    old = parse_config(example_data())
    data = example_data()
    data["channels"]["PT1"]["zero"] = 0.1
    data["channels"]["FT1"]["max"] = 30
    data["channels"]["FT1"]["name"] = "유량계"  # 이름은 측정값을 바꾸지 않는다
    data["channels"]["CT1"] = {
        "name": "전도도",
        "unit_id": 4,
        "min": 0,
        "max": 1000,
        "unit": "uS/cm",
    }
    assert calibration_changes(old, parse_config(data)) == ["CT1", "FT1.max", "PT1.zero"]


def test_saved_config_roundtrips_with_new_keys(tmp_path):
    cfg = parse_config(example_data())
    cfg.security.pin_hash = "pbkdf2_sha256$1$00$00"
    cfg.server.allowed_hosts = ["rig.lan"]
    save_config(cfg, tmp_path / "config.yaml")
    again = load_config(tmp_path / "config.yaml")
    assert again == cfg
