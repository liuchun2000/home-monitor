"""P2 MQTT 通知自测。

默认只测纯逻辑（payload / topic / Noop / 装配），不需要 broker。
带 --live 时用本地 emqx（默认 127.0.0.1:60102）做真实发布-订阅回环，
验证事件确实能到达 broker。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.models import Incident  # noqa: E402
from camwatch.notify import MqttNotifier, NoopNotifier  # noqa: E402


def make_incident() -> Incident:
    return Incident(
        camera_id="cam_front_door",
        space_id="space1",
        rule_id="fall",
        incident_type="fall",
        severity="critical",
        title="摔倒：测试事件",
        detail="姿态确认倒地，VLM 复核命中",
        evidence={"confidence": 0.91, "gates": {"pose": {"score": 0.87}}},
    )


def test_payload_and_topic() -> None:
    inc = make_incident()
    payload = MqttNotifier.payload(inc)
    data = json.loads(payload)
    assert data["camera_id"] == "cam_front_door"
    assert data["incident_type"] == "fall"
    assert data["severity"] == "critical"
    assert data["evidence"]["confidence"] == 0.91
    assert data["ts"] == inc.ts
    n = MqttNotifier.__new__(MqttNotifier)
    n.topic_prefix = "camwatch/incident"
    assert n.topic(inc) == "camwatch/incident/cam_front_door/fall"
    print("PASS: MQTT payload JSON 与主题构造正确")


def test_noop() -> None:
    n = NoopNotifier()
    assert n.publish(make_incident()) is False
    n.close()
    print("PASS: NoopNotifier 空实现安全")


def test_live(host: str, port: int, prefix: str) -> None:
    """真实发布-订阅回环：订阅主题，发一条事件，确认收到。"""
    import paho.mqtt.client as mqtt

    inc = make_incident()
    n = MqttNotifier(host, port, topic_prefix=prefix, qos=1, client_id="camwatch-selftest")
    topic = n.topic(inc)

    received: list[str] = []
    sub = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="camwatch-sub-selftest")

    def on_connect(c, ud, flags, reason, *a):
        c.subscribe(topic, qos=1)

    def on_message(c, ud, msg):
        received.append(msg.payload.decode("utf-8"))

    sub.on_connect = on_connect
    sub.on_message = on_message
    sub.connect_async(host, port, 30)
    sub.loop_start()
    time.sleep(0.6)

    n.start()
    time.sleep(0.6)
    ok = n.publish(inc)
    deadline = time.time() + 5
    while not received and time.time() < deadline:
        time.sleep(0.1)

    n.close()
    sub.loop_stop()
    sub.disconnect()

    assert ok, "publish 返回失败"
    assert received, "未从 emqx 收到事件（检查 broker 端口/匿名权限）"
    data = json.loads(received[0])
    assert data["incident_type"] == "fall"
    print(f"PASS: 真实 MQTT 回环成功，主题 {topic}，收到 {len(received[0])} 字节")


def main() -> None:
    test_payload_and_topic()
    test_noop()
    if "--live" in sys.argv:
        import os

        host = os.getenv("CAMWATCH_MQTT_HOST", "127.0.0.1")
        port = int(os.getenv("CAMWATCH_MQTT_PORT", "60102"))
        prefix = os.getenv("CAMWATCH_MQTT_TOPIC_PREFIX", "camwatch/incident")
        test_live(host, port, prefix)
    else:
        print("（纯逻辑测试完成；加 --live 参数可测真实 emqx 回环）")


if __name__ == "__main__":
    main()
