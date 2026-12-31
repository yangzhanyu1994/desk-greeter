"""待机语音唤醒模块（「你好松果」）单元测试。"""

from __future__ import annotations

import struct
import unittest

from greeter import voice_wake


def _make_pcm_frame(amplitude: int, samples: int = 1600) -> bytes:
    """生成指定幅值的 16-bit mono PCM 测试帧（默认 100ms @ 16kHz）。"""
    # 交替正负构成方波，RMS 精确等于 abs(amplitude)
    val = max(-32767, min(32767, int(amplitude)))
    data = [val if (i % 2 == 0) else -val for i in range(samples)]
    return struct.pack(f"<{samples}h", *data)


class VoiceWakeTests(unittest.TestCase):
    def test_match_wake_phrase_variants_and_rejects_false_positives(self) -> None:
        # 应命中的标准及常见中文语音近音变体
        for positive in (
            "你好松果",
            "你好，松果！",
            "你好松国",
            "你好送果",
            "你好小松果",
            "松果你好",
            "你好松果帮我看看这个",
            "哎你好松果",
        ):
            self.assertTrue(voice_wake.match_wake_phrase(positive), f"应命中: {positive}")

        # 应拒绝的误触短语或无关长句
        for negative in (
            "",
            "你好",
            "松果",
            "请问网关M200多少钱",
            "我觉得今天店里灯光不错，下次再带朋友来逛逛松果体验店",
            "早上好",
        ):
            self.assertFalse(voice_wake.match_wake_phrase(negative), f"不应误命中: {negative}")

    def test_energy_vad_segmenter_silence_and_speech(self) -> None:
        seg = voice_wake.EnergyVadSegmenter(
            sample_rate=16000,
            frame_ms=100,
            min_rms=600.0,
            min_speech_sec=0.4,
            max_speech_sec=1.5,
            silence_end_sec=0.3,
            pre_roll_frames=2,
        )
        quiet = _make_pcm_frame(80)
        loud = _make_pcm_frame(2500)

        # 纯安静环境始终返回 None（零云端请求）
        for _ in range(15):
            self.assertIsNone(seg.feed(quiet))

        # 极短瞬态噪声（2 帧 = 0.2s < 0.4s）后静音应被丢弃（第 3 帧触发 reset，随后 2 帧填满 pre-roll）
        self.assertIsNone(seg.feed(loud))
        self.assertIsNone(seg.feed(loud))
        for _ in range(5):
            self.assertIsNone(seg.feed(quiet))

        # 正常短语音（5 帧 = 0.5s）+ 静音尾帧（3 帧）应完整输出（含 pre-roll）
        for _ in range(5):
            self.assertIsNone(seg.feed(loud))
        out = None
        for _ in range(3):
            out = seg.feed(quiet)
        self.assertIsNotNone(out)
        assert out is not None
        # 2 帧 pre-roll + 5 帧语音 + 3 帧尾静音 = 10 帧 = 32000 字节
        self.assertEqual(len(out), 10 * len(quiet))

        wav = voice_wake.pcm16_to_wav_bytes(out, sample_rate=16000)
        self.assertTrue(wav.startswith(b"RIFF"))
        self.assertIn(b"WAVE", wav[:16])

    def test_listener_end_to_end_trigger_and_cooldown(self) -> None:
        calls: list[int] = []

        def fake_recognizer(wav_bytes: bytes) -> str:
            calls.append(len(wav_bytes))
            return "你好，松果！"

        listener = voice_wake.VoiceWakeListener(
            wake_phrase="你好松果",
            enabled=True,
            min_rms=500.0,
            cooldown_seconds=3.0,
            recognizer_fn=fake_recognizer,
        )
        quiet = _make_pcm_frame(50)
        loud = _make_pcm_frame(2400)

        # 先喂安静帧，再喂 0.6s 语音 + 0.5s 静音
        for _ in range(3):
            self.assertFalse(listener.process_pcm_frame(quiet, now=10.0))
        for _ in range(6):
            self.assertFalse(listener.process_pcm_frame(loud, now=10.5))
        triggered = False
        for _ in range(6):
            if listener.process_pcm_frame(quiet, now=11.0):
                triggered = True
                break
        self.assertTrue(triggered)
        self.assertEqual(len(calls), 1)

        hit = listener.poll_triggered()
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit["phrase"], "你好松果")
        self.assertIn("松果", hit["matched_text"])
        # 消费后再次轮询应为 None
        self.assertIsNone(listener.poll_triggered())

        # 冷却期内（12.0s < 11.0 + 3.0）不应重复调用识别器
        for _ in range(6):
            self.assertFalse(listener.process_pcm_frame(loud, now=12.0))
        for _ in range(6):
            self.assertFalse(listener.process_pcm_frame(quiet, now=12.2))
        self.assertEqual(len(calls), 1)

    def test_pause_synchronously_terminates_capture_process(self) -> None:
        class _FakeStdout:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class _FakeProc:
            def __init__(self) -> None:
                self.stdout = _FakeStdout()
                self.terminated = False
                self.waited = False

            def poll(self):
                return None if not self.terminated else 0

            def terminate(self) -> None:
                self.terminated = True

            def wait(self, timeout=None) -> int:
                self.waited = True
                return 0

            def kill(self) -> None:
                self.terminated = True

        listener = voice_wake.VoiceWakeListener(enabled=True)
        fake_proc = _FakeProc()
        listener._capture_proc = fake_proc  # type: ignore[assignment]
        listener.pause()
        self.assertTrue(fake_proc.terminated)
        self.assertTrue(fake_proc.waited)
        self.assertTrue(fake_proc.stdout.closed)
        self.assertIsNone(listener._capture_proc)

    def test_maix_kws_far_field_defaults_and_clear_interval(self) -> None:
        # 实测 1-2m 远场标准发音得分在 0.21-0.25，默认阈值须低于 0.22 且保留四音节以上词条
        self.assertLessEqual(voice_wake.DEFAULT_MAIX_KWS_GATE, 0.20)
        self.assertGreaterEqual(voice_wake.DEFAULT_MAIX_KWS_GATE, 0.15)
        self.assertIn("ni3 hao3 song1 guo3", voice_wake.DEFAULT_WAKE_PINYIN)
        self.assertIn("ni3 hao3 xiao3 song1 guo3", voice_wake.DEFAULT_WAKE_PINYIN)
        self.assertGreaterEqual(voice_wake.DEFAULT_MAIX_KWS_CLEAR_FRAMES, 60)
        self.assertGreater(voice_wake.DEFAULT_KWS_MIC_DIG_GAIN, voice_wake.DEFAULT_O5_MIC_DIG_GAIN)
        self.assertEqual(voice_wake.DEFAULT_O5_MIC_DIG_GAIN, 15)


if __name__ == "__main__":
    unittest.main()
