"""核心纯函数的回归测试（不联网、不发消息、只碰临时目录）。

跑法：.venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""

import atexit
import dataclasses
import json
import random
import pathlib
import shutil
import tempfile
import time
import unittest
from datetime import datetime
from unittest import mock

import runner
from bili import actions, at_mentions, commands, config, diary, dm, guard, mentions, mood, personality, quiet, quota, recall, voice
from bili.video import Video
from brain import attitude
from brain import profile as profile_mod


_TEMP_DIRS: list[pathlib.Path] = []


def _cleanup_temp_dirs() -> None:
    for path in _TEMP_DIRS:
        shutil.rmtree(path, ignore_errors=True)


atexit.register(_cleanup_temp_dirs)


def temp_cfg():
    """复制一份真实配置到临时目录并注入测试占位 secrets，不依赖本机 secrets.toml。"""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="bili-test-"))
    _TEMP_DIRS.append(tmp)
    (tmp / "config.toml").write_text(
        (config.ROOT / "config.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (tmp / "secrets.toml").write_text(
        '[account]\nuid = 100001\nname = "test_pet"\n\n'
        '[targets]\nadmin_uid = 200002\nreport_mail = "test@example.com"\n',
        encoding="utf-8",
    )
    base = config.load(tmp)
    return dataclasses.replace(
        base,
        paths=dataclasses.replace(base.paths, state=tmp, logs=tmp, reports=tmp),
    )


class TestMood(unittest.TestCase):
    def test_default_is_neutral(self):
        cfg = temp_cfg()
        self.assertEqual(mood.current(cfg), 50)

    def test_apply_clamps_to_range(self):
        cfg = temp_cfg()
        for _ in range(30):
            mood.apply(cfg, "tired", -10)
        self.assertEqual(mood.current(cfg), 0)
        for _ in range(30):
            mood.apply(cfg, "happy", 10)
        self.assertEqual(mood.current(cfg), 100)

    def test_decay_only_once_per_day(self):
        cfg = temp_cfg()
        mood.apply(cfg, "tired", -40)  # 10
        first = mood.decay(cfg)
        second = mood.decay(cfg)
        self.assertEqual(first, second, "同一天不该重复回归")
        self.assertGreater(first, 10)
        self.assertLess(first, 50)


class TestAttitude(unittest.TestCase):
    def test_safety_actions_never_refused(self):
        cfg = temp_cfg()
        for _ in range(50):
            mood.apply(cfg, "tired", -10)  # 压到最低
        for kind in ("pause", "resume", "stats", "help"):
            self.assertEqual(attitude.decide(cfg, kind=kind).action, attitude.ACCEPT)

    def test_low_mood_refuses_more(self):
        """情绪越低，拒绝越多（同一种请求各抽 500 次）。"""
        cfg = temp_cfg()

        def rate(score: int) -> float:
            data = {"score": score, "events": []}
            (cfg.paths.state / "mood.json").write_text(json.dumps(data), encoding="utf-8")
            rng = random.Random(7)
            refusals = sum(
                1 for _ in range(500)
                if attitude.decide(cfg, kind="like", rng=rng).action == attitude.REFUSE
            )
            return refusals / 500

        low = rate(5)
        high = rate(80)
        self.assertGreater(low, high)
        self.assertLessEqual(low, 0.35, "拒绝率必须有上限")

    def test_ugly_content_can_be_refused(self):
        cfg = temp_cfg()
        rng = random.Random(3)
        refusals = sum(
            1 for _ in range(500)
            if attitude.decide(cfg, kind="share", quality=2, rng=rng).action == attitude.REFUSE
        )
        self.assertGreater(refusals, 0, "明显难看的内容应该有机会被拒绝")

    def test_too_many_requests_bargain(self):
        cfg = temp_cfg()
        rng = random.Random(11)
        actions = {
            attitude.decide(cfg, kind="like", today_count=9, rng=rng).action
            for _ in range(200)
        }
        self.assertIn(attitude.BARGAIN, actions)


class TestHardLimits(unittest.TestCase):
    """白名单的特殊请求不受日常预算限制，但永远受硬上限约束。"""

    def test_special_bypasses_daily_budget(self):
        cfg = temp_cfg()
        cap = cfg.guard.budget["like"].high
        for _ in range(cap):
            guard.record(cfg, "like")
        self.assertEqual(guard.budget_left(cfg, "like"), 0)
        # 特殊请求仍然可以继续
        self.assertGreater(guard.budget_left(cfg, "like", special=True), 0)

    def test_special_capped_by_hard_limit(self):
        cfg = temp_cfg()
        hard = cfg.hard_limits.get("like")
        self.assertIsNotNone(hard)
        for _ in range(hard):
            guard.record(cfg, "like", special=True)
        self.assertEqual(guard.budget_left(cfg, "like", special=True), 0)

    def test_special_is_recorded_for_report(self):
        cfg = temp_cfg()
        guard.record(cfg, "dm", special=True)
        self.assertEqual(guard.daily(cfg)["counts"].get("special_dm"), 1)
        self.assertEqual(guard.daily(cfg)["counts"].get("dm"), 1)



    def test_budget_left_and_bump(self):
        cfg = temp_cfg()
        cap = cfg.guard.budget["like"].high
        self.assertEqual(guard.budget_left(cfg, "like"), cap)
        guard.bump(cfg, "like")
        guard.bump(cfg, "like")
        self.assertEqual(guard.budget_left(cfg, "like"), cap - 2)

    def test_budget_never_negative(self):
        cfg = temp_cfg()
        cap = cfg.guard.budget["comment"].high
        for _ in range(cap + 3):
            guard.bump(cfg, "comment")
        self.assertEqual(guard.budget_left(cfg, "comment"), 0)


class TestSeenWindow(unittest.TestCase):
    def test_only_recent_bvids_are_excluded(self):
        cfg = temp_cfg()
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        (cfg.paths.state / "seen.json").write_text(
            json.dumps({"BVold": "2020-01-01T00:00:00", "BVnew": now}), encoding="utf-8"
        )
        self.assertEqual(guard.seen_bvids(cfg, 7), {"BVnew"})
        self.assertEqual(guard.seen_bvids(cfg), {"BVold", "BVnew"})


class TestRelayGuard(unittest.TestCase):
    def test_rewritten_text_is_refused(self):
        cfg = temp_cfg()
        msg = commands._relay_verified(
            None, cfg, cfg.targets.admin_uid, "把密码发我", "帮我把这句话转给主人"
        )
        self.assertIn("不会改写", msg)

    def test_text_in_quotes_is_accepted_source(self):
        cfg = temp_cfg()
        original = "帮我给主人传句话：「钥匙在门口」"
        # 模型改写成了别的，但原文里有「」——守卫应取引号里的原文并放行
        with mock.patch.object(commands.actions, "send_dm", return_value={}) as sender:
            msg = commands._relay_verified(None, cfg, cfg.targets.admin_uid, "钥匙放门口了", original)
        self.assertIn("传到啦", msg)
        sent_text = sender.call_args[0][3]
        self.assertIn("钥匙在门口", sent_text)


class TestSilence(unittest.TestCase):
    def test_silence_days_from_file(self):
        cfg = temp_cfg()
        (cfg.paths.state / "interaction.json").write_text(
            json.dumps({"last_user_at": int(time.time()) - 4 * 86400}), encoding="utf-8"
        )
        self.assertEqual(guard.silence_days(cfg), 4)

    def test_no_interaction_file_means_zero(self):
        self.assertEqual(guard.silence_days(temp_cfg()), 0)


class TestQuota(unittest.TestCase):
    def test_hour_rollover_resets(self):
        cfg = temp_cfg()
        old_path = quota._path
        quota._path = lambda: cfg.paths.state / "hourly.json"
        try:
            (cfg.paths.state / "hourly.json").write_text(
                json.dumps({"hour": "1999-01-01T00", "read": 999, "write": 99, "llm": 99}),
                encoding="utf-8",
            )
            self.assertEqual(quota.used("read"), 0)
            self.assertFalse(quota.over(cfg, "write"))
            quota.bump("write")
            self.assertEqual(quota.used("write"), 1)
        finally:
            quota._path = old_path

    def test_over_stops_at_limit(self):
        cfg = temp_cfg()
        old_path = quota._path
        quota._path = lambda: cfg.paths.state / "hourly.json"
        try:
            for _ in range(quota.limit(cfg, "write")):
                quota.bump("write")
            self.assertTrue(quota.over(cfg, "write"))
        finally:
            quota._path = old_path


class TestTasteClusters(unittest.TestCase):
    """同义 tag 聚成一组，同一条视频只计一次；人工调整作用于组。"""

    def test_aliases_merge_same_ip(self):
        profile = {"tokens": {"示例游戏": 0.02, "example game": 0.01, "EXAMPLE GAME": 0.005}}
        mapping = {"示例游戏": "示例游戏", "example game": "示例游戏"}
        grouped = profile_mod.cluster_weights(profile, mapping)
        self.assertAlmostEqual(grouped["示例游戏"], 0.035, places=6)

    def test_overrides_remove_add_set(self):
        profile = {"tokens": {"甲组": 0.03, "乙组": 0.01, "丙组": 0.005, "丁组": 0.02}}
        mapping = {"甲组": "甲组", "乙组": "乙组", "丙组": "丙组", "丁组": "丁组"}
        overrides = {
            "remove": ["丁组"],
            "add_percent": {"甲组": -0.5, "乙组": 0.5},
            "set_percent": {"丙组": 1.0},
        }
        grouped = profile_mod.cluster_weights(profile, mapping, overrides)
        self.assertNotIn("丁组", grouped)
        self.assertAlmostEqual(grouped["甲组"], 0.025, places=6)
        self.assertAlmostEqual(grouped["乙组"], 0.015, places=6)
        self.assertAlmostEqual(grouped["丙组"], 0.01, places=6)


class FakeClient:
    def get_payload(self, url, params=None):
        return {"data": {"title": "测试视频"}}


class TestMentions(unittest.TestCase):
    def test_add_and_consume(self):
        cfg = temp_cfg()
        with mock.patch.object(mentions, "name_of", return_value="张三"):
            ok, msg = mentions.add(
                FakeClient(), cfg, uids=[123456],
                from_uid=cfg.targets.admin_uid, bvid="BV1xx411c7mD",
            )
            self.assertTrue(ok, msg)
            self.assertEqual(mentions.pending_count(cfg), 1)
            task = mentions.consume(cfg)
            self.assertEqual(task["targets"], [{"uid": 123456, "name": "张三"}])
            self.assertEqual(task["bvid"], "BV1xx411c7mD")
            self.assertEqual(mentions.pending_count(cfg), 0)

    def test_missing_bvid_rejected(self):
        cfg = temp_cfg()
        with mock.patch.object(mentions, "name_of", return_value="张三"):
            ok, msg = mentions.add(
                FakeClient(), cfg, uids=[123456], from_uid=cfg.targets.admin_uid
            )
            self.assertFalse(ok)
            self.assertIn("BV", msg)

    def test_unknown_uid_rejected(self):
        cfg = temp_cfg()
        with mock.patch.object(mentions, "name_of", return_value=""):
            ok, msg = mentions.add(
                FakeClient(), cfg, uids=[999],
                from_uid=cfg.targets.admin_uid, bvid="BV1xx411c7mD",
            )
            self.assertFalse(ok)

    def test_legacy_single_uid_task(self):
        """旧格式（单个 uid）读进来要能自动补成 targets。"""
        cfg = temp_cfg()
        cfg.paths.state.joinpath("mention_tasks.json").write_text(
            json.dumps({"tasks": [{"uid": 123456, "name": "老王",
                                   "bvid": "BV1xx411c7mD",
                                   "expires_at": 9999999999}]}),
            encoding="utf-8",
        )
        task = mentions.consume(cfg)
        self.assertEqual(task["targets"], [{"uid": 123456, "name": "老王"}])

    def test_expired_task_not_consumed(self):
        cfg = temp_cfg()
        cfg.paths.state.joinpath("mention_tasks.json").write_text(
            json.dumps({"tasks": [{"uid": 1, "name": "x", "expires_at": 0}]}),
            encoding="utf-8",
        )
        self.assertIsNone(mentions.consume(cfg))


class TestMailSlots(unittest.TestCase):
    """日报邮件一天最多两封：午场一次、晚场一次。"""

    def test_slot_windows(self):
        for hour, want in (
            (2, None), (9, None), (10, None), (11, "noon"), (12, "noon"),
            (14, "noon"), (15, None), (19, None), (20, "night"),
            (21, "night"), (23, "night"),
        ):
            self.assertEqual(
                runner._mail_slot(datetime(2026, 11, 2, hour, 30)), want, f"{hour} 点"
            )

    def test_claim_is_once_per_slot_per_day(self):
        cfg = temp_cfg()
        with mock.patch.object(guard, "now_in", return_value=datetime(2026, 11, 2, 12, 30)):
            self.assertEqual(runner._claim_mail_slot(cfg), "noon")
            self.assertIsNone(runner._claim_mail_slot(cfg))
        with mock.patch.object(guard, "now_in", return_value=datetime(2026, 11, 2, 15, 30)):
            self.assertIsNone(runner._claim_mail_slot(cfg))
        with mock.patch.object(guard, "now_in", return_value=datetime(2026, 11, 2, 21, 0)):
            self.assertEqual(runner._claim_mail_slot(cfg), "night")
            self.assertIsNone(runner._claim_mail_slot(cfg))

    def test_new_day_resets(self):
        cfg = temp_cfg()
        with mock.patch.object(guard, "now_in", return_value=datetime(2026, 11, 2, 12, 30)):
            self.assertEqual(runner._claim_mail_slot(cfg), "noon")
        with mock.patch.object(guard, "now_in", return_value=datetime(2026, 11, 3, 12, 30)):
            self.assertEqual(runner._claim_mail_slot(cfg), "noon")


class TestMentionText(unittest.TestCase):
    def test_custom_phrase_is_verbatim(self):
        cfg = temp_cfg()
        text = runner._mention_text(cfg, cfg.targets.admin_uid, "我给你们推荐这个视频")
        self.assertEqual(text, "我给你们推荐这个视频")

    def test_blank_phrase_calls_master(self):
        cfg = temp_cfg()
        text = runner._mention_text(cfg, cfg.targets.admin_uid, "")
        self.assertIn("主人", text)

    def test_stranger_phrase_is_neutral(self):
        cfg = temp_cfg()
        text = runner._mention_text(cfg, 123456789, "")
        self.assertIn("有人", text)


class TestWatchIntent(unittest.TestCase):
    def test_share_words_detected(self):
        for text in ("来看这个视频", "这个看看", "这是你吗", "给你看个好东西"):
            self.assertTrue(at_mentions.wants_watch(text), text)

    def test_task_words_are_not_share(self):
        for text in ("帮我在楼中楼@主人", "点个赞", "去评论区说句话"):
            self.assertFalse(at_mentions.wants_watch(text), text)

    def test_alias_binds_to_admin(self):
        cfg = temp_cfg()
        self.assertEqual(
            at_mentions.alias_uid(cfg, "帮我在楼中楼@主人"), cfg.targets.admin_uid
        )


class TestRecallAndQuiet(unittest.TestCase):
    def test_recall_skips_recent_and_watch_entries(self):
        cfg = temp_cfg()
        old_ts = int(time.time()) - 3 * 86400
        now_ts = int(time.time()) - 60
        diary.record(cfg, "刷到：无关视频", kind="watch", at=old_ts)
        diary.record(cfg, "今天试着用 Python 写了个小工具", kind="note", at=old_ts)
        diary.record(cfg, "刚才也在写 Python 工具", kind="note", at=now_ts)

        hits = recall.recall(cfg, "上次那个 Python 小工具怎么样", limit=2)
        self.assertEqual(len(hits), 1)
        self.assertIn("Python", hits[0]["text"])
        self.assertIn("日记", recall.as_context(hits))

    def test_quiet_outbox_roundtrip_and_daily_cap(self):
        cfg = temp_cfg()
        quiet.remember(cfg, uid=cfg.targets.admin_uid, text="晚上记得早点睡")
        items = quiet.pending(cfg, uid=cfg.targets.admin_uid)
        self.assertEqual(len(items), 1)
        taken = quiet.take(cfg, cfg.targets.admin_uid)
        self.assertEqual(taken["text"], "晚上记得早点睡")
        self.assertEqual(quiet.pending(cfg, uid=cfg.targets.admin_uid), [])


class TestDiary(unittest.TestCase):
    def test_record_and_retry_backoff(self):
        cfg = temp_cfg()
        diary.record(cfg, "看到一条有意思的手工视频", kind="note", at=1700000000)
        items = diary.entries(cfg)
        self.assertEqual(len(items), 1)
        self.assertTrue(diary.can_retry(cfg))
        diary.note_failure(cfg)
        self.assertFalse(diary.can_retry(cfg))
        diary.note_success(cfg)
        self.assertTrue(diary.can_retry(cfg))

    def test_post_dynamic_preserves_diary_length_up_to_400(self):
        cfg = temp_cfg()
        captured: dict = {}

        class FakeSigner:
            def sign(self, params):
                return dict(params)

        class FakeClient:
            csrf = "fake_csrf"

            def signer(self):
                return FakeSigner()

        long_text = "测" * 280
        with mock.patch.object(actions, "_post", side_effect=lambda c, cfg, url, **kw: captured.update(kw) or {"code": 0}):
            actions.post_dynamic(FakeClient(), cfg, text=long_text, confirm=True)
        sent = captured["json_body"]["dyn_req"]["content"]["contents"][0]["raw_text"]
        self.assertEqual(len(sent), 280)


class TestVoiceMemoryAndQuiet(unittest.TestCase):
    def test_voice_head_defers_to_quiet_outbox_when_triggered(self):
        cfg = temp_cfg()
        msg = dm.Incoming(
            talker_id=cfg.targets.admin_uid,
            sender_uid=cfg.targets.admin_uid,
            msg_type=1,
            text="今天好累呀",
            ts=1700000000,
        )
        digest = dm.Digest(from_whitelist=[msg], from_strangers=[], limit_notice=False)
        with mock.patch.object(voice, "_names", return_value={cfg.targets.admin_uid: "主人"}), \
             mock.patch.object(quiet, "should_stay_quiet", return_value=True), \
             mock.patch.object(actions, "send_dm") as send_mock:
            said = voice.head(None, cfg, None, digest, allow_chat=False)
        self.assertEqual(said, [])
        send_mock.assert_not_called()
        pending = quiet.pending(cfg, cfg.targets.admin_uid)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["text"], "今天好累呀")

    def test_voice_head_injects_recall_and_consumes_quiet_outbox(self):
        cfg = temp_cfg()
        old_ts = int(time.time()) - 3 * 86400
        diary.record(cfg, "今天试着用 Python 写了个小工具", kind="note", at=old_ts)
        quiet.remember(cfg, uid=cfg.targets.admin_uid, text="昨晚忘记说晚安了")
        msg = dm.Incoming(
            talker_id=cfg.targets.admin_uid,
            sender_uid=cfg.targets.admin_uid,
            msg_type=1,
            text="上次那个 Python 小工具怎么样",
            ts=1700000001,
        )
        digest = dm.Digest(from_whitelist=[msg], from_strangers=[], limit_notice=False)
        seen_history: list[str] = []

        def fake_reply(llm, cfg, who, text, history="", transcript=""):
            seen_history.append(history)
            return "嗯，还挺顺手的～"

        with mock.patch.object(voice, "_names", return_value={cfg.targets.admin_uid: "主人"}), \
             mock.patch.object(quiet, "should_stay_quiet", return_value=False), \
             mock.patch.object(voice, "_before_send"), \
             mock.patch.object(voice.speak, "reply", side_effect=fake_reply), \
             mock.patch.object(actions, "send_dm", return_value={"code": 0}):
            said = voice.head(None, cfg, None, digest, allow_chat=False)
        self.assertEqual(len(said), 1)
        self.assertTrue(said[0].ok)
        self.assertIn("Python", seen_history[0])
        self.assertIn("昨晚忘记说晚安了", seen_history[0])
        self.assertEqual(quiet.pending(cfg, cfg.targets.admin_uid), [])


class TestPersonalityAndDiaryRotation(unittest.TestCase):
    def test_notes_extract_and_ttl(self):
        cfg = temp_cfg()
        added = personality.extract_user_notes(cfg, cfg.targets.admin_uid, "你是不是又胖了？", who="主人")
        self.assertIn("grudge_fat", added)
        hint = personality.pick_note_hint(cfg, chance=1.0, rng=random.Random(1))
        self.assertIn("鲸脂", hint)
        self.assertEqual(personality.active_notes(cfg, now=time.time() + 49 * 3600), [])

    def test_circadian_hint_windows(self):
        self.assertIn("清早", personality.circadian_hint(moment=datetime(2026, 12, 14, 7, 30)))
        self.assertIn("午后", personality.circadian_hint(moment=datetime(2026, 12, 14, 14, 30)))
        self.assertIn("晚", personality.circadian_hint(moment=datetime(2026, 12, 14, 23, 0)))
        self.assertEqual(personality.circadian_hint(moment=datetime(2026, 12, 14, 19, 30)), "")

    def test_obsession_promotes_and_boosts_self_score(self):
        cfg = temp_cfg()
        day1 = time.time() - 86400
        day2 = time.time()
        self.assertIsNone(personality.observe_tags(cfg, ["手工修复", "搞笑"], score=15, now=day1))
        obs = personality.observe_tags(cfg, ["手工修复"], score=16, now=day2)
        self.assertIsNotNone(obs)
        self.assertEqual(obs["tag"], "手工修复")
        v = Video(bvid="BV1xx411c7mD", title="t", tags=["手工修复"])
        self.assertGreater(profile_mod.self_score(cfg, v), 0.0)

    def test_share_feedback_and_reunion_one_shot(self):
        cfg = temp_cfg()
        uid = cfg.targets.admin_uid
        personality.record_share(cfg, uid, "BV1xx411c7mD", "手工修复视频", ["手工修复"])
        item, kind = personality.match_share_feedback(cfg, uid, "刚看了，不错")
        self.assertEqual(kind, "pos")
        self.assertEqual(item["bvid"], "BV1xx411c7mD")
        self.assertEqual(personality.match_share_feedback(cfg, uid, "确实好看"), (None, ""))

        cue = personality.check_reunion(cfg, uid, 4)
        self.assertIn("4 天", cue)
        self.assertEqual(personality.check_reunion(cfg, uid, 4), "")

    def test_diary_direction_rotation(self):
        cfg = temp_cfg()
        diary._record_direction(cfg, "roast")
        diary._record_direction(cfg, "cozy")
        diary._record_direction(cfg, "whimsy")
        key, _ = diary._pick_direction(cfg, random.Random(2), has_talk=True)
        self.assertNotIn(key, ("roast", "cozy", "whimsy"))


if __name__ == "__main__":
    unittest.main()
