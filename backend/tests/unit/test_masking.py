from __future__ import annotations

import structlog

from app.security.masking import StreamMasker, mask_pii, mask_pii_deep, mask_pii_event


def test_masks_common_pii() -> None:
    text = (
        "Contact alice@example.com or 13800138000. ID 110101199001011234, card 4111 1111 1111 1111."
    )

    masked = mask_pii(text)

    assert "alice@example.com" not in masked
    assert "13800138000" not in masked
    assert "110101199001011234" not in masked
    assert "4111 1111 1111 1111" not in masked
    assert "[EMAIL]" in masked
    assert "[PHONE]" in masked
    assert "[ID]" in masked
    assert "[CARD]" in masked


def test_leaves_normal_text_alone() -> None:
    assert mask_pii("hello world") == "hello world"


PHONE = "13800138000"
SPACED = "138 0013 8000"


def test_spaced_phone_is_masked() -> None:
    """「138 0013 8000」这种写法只匹配连续 11 位会漏。"""

    assert mask_pii(f"客户电话 {SPACED}，请回电") == "客户电话 [PHONE]，请回电"


def test_mask_is_idempotent() -> None:
    once = mask_pii(f"电话 {PHONE}")
    assert mask_pii(once) == once == "电话 [PHONE]"


def test_nested_structures_are_masked() -> None:
    payload = {
        "event": "confirm_requested",
        "question": f"确认给张伟（{PHONE}）建待办？",
        "details": {"items": [{"note": f"备用号 {SPACED}"}, f"手机 {PHONE}"]},
        "count": 3,
    }
    masked = mask_pii_deep(payload)
    assert PHONE not in str(masked) and SPACED not in str(masked)
    assert masked["count"] == 3, "非字符串字段原样保留"


def test_log_event_processor_masks_message_and_fields() -> None:
    event = mask_pii_event(None, "info", {"event": f"回电 {PHONE}", "phone": SPACED, "n": 1})
    assert event["event"] == "回电 [PHONE]"
    assert event["phone"] == "[PHONE]"
    assert event["n"] == 1


def test_stream_masker_holds_prefix_split_across_frames() -> None:
    """流式把号码切成三帧时，逐帧正则都看不出号码，必须靠缓冲把尾巴扣住。"""

    masker = StreamMasker()
    frames = ["客户手机 186", "1234", "5678，稍后联系"]
    emitted = "".join(masker.feed(frame) for frame in frames) + masker.flush()
    assert "18612345678" not in emitted
    assert emitted == "客户手机 [PHONE]，稍后联系"


def test_stream_masker_keeps_ordinary_numbers_intact() -> None:
    masker = StreamMasker()
    emitted = "".join(masker.feed(frame) for frame in ["保费 ", "12800", " 元"]) + masker.flush()
    assert emitted == "保费 12800 元", "不是手机号开头的数字不能被吞"


def test_capture_logs_with_processor_masks_fields() -> None:
    """走一遍 structlog 事件链：`phone` 这种自由字段只能靠内容遮罩，key 名单管不到。"""

    with structlog.testing.capture_logs(processors=[mask_pii_event]) as logs:
        structlog.get_logger("probe").info("call_note", phone=SPACED, text=f"回电 {PHONE}")
    assert logs and logs[0]["phone"] == "[PHONE]"
    assert logs[0]["text"] == "回电 [PHONE]"
