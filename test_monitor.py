#!/usr/bin/env python3
"""Автотесты всех кейсов Recall-First фильтрации, цен, скидок, дат, миграции и форматирования."""

from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from bs4 import BeautifulSoup

import monitor


def make_card(
    title: str = "Herní PC",
    raw_price: str = "20 000 Kč",
    raw_date: str = "- [28.12. 2026]",
    market_code: str = "CZ",
    ad_id: str = "228999111",
    views: int | None = 42,
    now_prague: dt.datetime | None = None,
) -> monitor.ListingCard:
    ref = now_prague or dt.datetime(2026, 12, 28, 14, 0, tzinfo=monitor.PRAGUE_TZ)
    market = monitor.MARKET_BY_CODE[market_code]
    return monitor.ListingCard(
        market=market,
        ad_id=ad_id,
        title=title,
        url=f"{market.base_url}/inzerat/{ad_id}/test.php",
        price=monitor.parse_price(raw_price),
        city="Praha 4" if market_code == "CZ" else "Bratislava",
        date=monitor.parse_listing_date(raw_date, now_prague=ref),
        views=views,
    )


class RecallFirstMonitorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ref_now = dt.datetime(2026, 12, 28, 14, 0, tzinfo=monitor.PRAGUE_TZ)

    def test_title_with_trade_for_ps5_or_notebook_passes(self) -> None:
        card = make_card("Herní PC RTX 3080, možná výměna za PS5 nebo notebook", "22 000 Kč", now_prague=self.ref_now)
        res = monitor.analyze_listing(card, "Prodám výkonný herní počítač, případně vyměním za MacBook nebo PS5.")
        self.assertTrue(res.keep)
        self.assertEqual(res.tier, 1)
        self.assertIn("RTX 3080", res.signals)

    def test_short_private_ad_dohodou_without_cpu_gpu_passes_with_low_info(self) -> None:
        card = make_card("Predám herný PC, dohodou", "Dohodou", market_code="SK", now_prague=self.ref_now)
        self.assertTrue(card.price.is_negotiable)
        cand, status = monitor.evaluate_card_for_processing(card, None)
        self.assertIsNotNone(cand, status)
        res = monitor.analyze_listing(card, "Predám herný PC, cena dohodou, info v správe.")
        self.assertTrue(res.keep)
        self.assertTrue(res.is_low_info)
        self.assertEqual(res.tier, 2)

    def test_past_gtx1060_ddr3_with_rtx4070_passes_without_false_ban(self) -> None:
        # Даже если в заголовке упомянуто DDR3, а в тексте dříve GTX 1060, наличие RTX 4070 спасает объявление
        card = make_card("Herní PC RTX 4070 (staré DDR3 přidám zdarma)", "23 500 Kč", now_prague=self.ref_now)
        desc = "Nová sestava s RTX4070 12GB a Ryzen 5 5600. Dříve GTX 1060 / DDR3 v minulém Optiplexu."
        res = monitor.analyze_listing(card, desc)
        self.assertTrue(res.keep)
        self.assertEqual(res.tier, 1)
        self.assertIn("RTX 4070", res.signals)

    def test_pc_plus_monitor_144hz_passes_cleanly(self) -> None:
        card = make_card("Herní PC RTX 3070 + monitor 144Hz", "19 500 Kč", now_prague=self.ref_now)
        res = monitor.analyze_listing(card, "Komplet herní sestava s monitorem AOC 24G2U 144Hz.")
        self.assertTrue(res.keep)
        self.assertFalse(res.is_maybe_part)
        self.assertEqual(res.tier, 1)
        self.assertIn("RTX 3070", res.signals)

    def test_upgrade_clause_podporuje_5800x3d_does_not_false_trigger_signal(self) -> None:
        card = make_card("Herný PC Ryzen 5 5600 + RTX 3060 12GB", "650 €", market_code="SK", now_prague=self.ref_now)
        desc = "Základná doska MSI B550-A PRO (doska podporuje aj 5800X3D a 5700X3D). RAM 16GB DDR4."
        res = monitor.analyze_listing(card, desc)
        self.assertTrue(res.keep)
        self.assertNotIn("5800X3D", res.signals)
        self.assertNotIn("5700X3D", res.signals)
        self.assertNotEqual(res.tier, 1)
        self.assertIn("16GB RAM", res.nuances)

    def test_rx7600_gpu_vs_ryzen_5_7600_cpu_separation(self) -> None:
        # 1) RX 7600 — начальная видеокарта (Tier 3), НЕ должна давать сигнал Ryzen 5 7600
        gpu_card = make_card("Herní PC i5-12400F, Radeon RX 7600 8GB", "15 500 Kč", now_prague=self.ref_now)
        gpu_res = monitor.analyze_listing(gpu_card, "Procesor i5 12400F, grafika AMD RX 7600, 16GB DDR4.")
        self.assertTrue(gpu_res.keep)
        self.assertNotIn("Ryzen 5 7600", gpu_res.signals)
        self.assertEqual(gpu_res.tier, 3)

        # 2) Ryzen 5 7600 — процессор AM5 (Tier 1 + сигнал Ryzen 5 7600)
        cpu_card = make_card("Herní PC Ryzen 5 7600, RTX 3060 12GB", "17 900 Kč", now_prague=self.ref_now)
        cpu_res = monitor.analyze_listing(cpu_card, "Procesor AMD Ryzen 5 7600, deska B650, 32GB RAM.")
        self.assertTrue(cpu_res.keep)
        self.assertIn("Ryzen 5 7600", cpu_res.signals)
        self.assertEqual(cpu_res.tier, 1)

    def test_16gb_vram_with_32gb_ram_does_not_flag_16gb_ram_nuance(self) -> None:
        card = make_card("Herní PC RTX 4060 Ti 16GB + 32GB DDR4", "21 000 Kč", now_prague=self.ref_now)
        res = monitor.analyze_listing(card, "Grafika MSI RTX 4060 Ti 16GB, paměť 32GB DDR4 (2x16GB), Ryzen 7 5700X.")
        self.assertTrue(res.keep)
        self.assertIn("RTX 4060 Ti", res.signals)
        self.assertIn("32GB", res.signals)
        self.assertNotIn("16GB RAM", res.nuances)

        # Даже если системная ОЗУ не упомянута, 16GB у RTX 4060 Ti 16GB не должна давать нюанс 16GB RAM
        card2 = make_card("Herní PC Ryzen 5 5600, RTX 4060 Ti 16GB", "18 900 Kč", now_prague=self.ref_now)
        res2 = monitor.analyze_listing(card2, "Grafická karta GeForce RTX 4060 Ti 16GB GDDR6, 1TB NVMe.")
        self.assertNotIn("16GB RAM", res2.nuances)

    def test_smart_price_parser_variants(self) -> None:
        p1 = monitor.parse_price("19 990,- Kč")
        self.assertFalse(p1.is_negotiable)
        self.assertEqual(p1.amount, 19990)

        p2 = monitor.parse_price("24.500 Kč")
        self.assertFalse(p2.is_negotiable)
        self.assertEqual(p2.amount, 24500)

        p3 = monitor.parse_price("799,99 €")
        self.assertFalse(p3.is_negotiable)
        self.assertEqual(p3.amount, 800)

        for neg in ("1 Kč", "1 €", "100 Kč", "1234 Kč", "Dohodou", "V textu", "Nabídněte", "Ponúknite", ""):
            pn = monitor.parse_price(neg)
            self.assertTrue(pn.is_negotiable, f"Expected negotiable for {neg!r}")
            self.assertIsNone(pn.amount)

    def test_drops_koupim_steam_frame_and_standalone_ram(self) -> None:
        c_buy = make_card("Koupím herní PC do 25 000 Kč", "25 000 Kč", now_prague=self.ref_now)
        self.assertFalse(monitor.analyze_listing(c_buy, "Nabídněte").keep)

        c_vr = make_card("Valve Steam Frame VR headset 256GB", "14 000 Kč", now_prague=self.ref_now)
        self.assertFalse(monitor.analyze_listing(c_vr, "Nové VR brýle").keep)

        c_ram = make_card("RAM DDR4 Kingston Fury 16GB 3200MHz", "900 Kč", now_prague=self.ref_now)
        self.assertFalse(monitor.analyze_listing(c_ram, "Plně funkční paměti").keep)

    def test_freshness_and_price_drop_on_day_4(self) -> None:
        # 1) Новое объявление старше 2 дней (например 24.12 при сегодня 28.12 -> 4 дня) отсекается
        old_new = make_card("Herní PC RTX 3070", "20 000 Kč", "- [24.12. 2026]", now_prague=self.ref_now)
        self.assertEqual(old_new.date.age_days, 4)
        cand_old, reason_old = monitor.evaluate_card_for_processing(old_new, None)
        self.assertIsNone(cand_old)
        self.assertEqual(reason_old, "old_unseen")

        # 2) Дороже потолка (32 000 Kč) в день публикации -> не шлётся, но запоминается
        high_card = make_card("Herní PC RTX 4070 Super", "32 000 Kč", "- [28.12. 2026]", now_prague=self.ref_now)
        cand_high, reason_high = monitor.evaluate_card_for_processing(high_card, None)
        self.assertIsNone(cand_high)
        self.assertEqual(reason_high, "above_max_tracked")

        # 3) На 4-й день (age_days = 4 <= 7) цена снижается 32 000 -> 24 000 Kč -> ЦЕНА В БЮДЖЕТ!
        stored_high = {
            "last_price": 32000,
            "sent": False,
            "sent_price": None,
            "fail_count": 0,
            "first_seen": 1735000000,
            "last_seen": 1735000000,
        }
        dropped_day4 = make_card("Herní PC RTX 4070 Super", "24 000 Kč", "- [24.12. 2026]", now_prague=self.ref_now)
        cand_drop, reason_drop = monitor.evaluate_card_for_processing(dropped_day4, stored_high)
        self.assertIsNotNone(cand_drop)
        assert cand_drop is not None
        self.assertEqual(reason_drop, "candidate_into_budget")
        self.assertEqual(cand_drop.trigger, "into_budget")
        self.assertEqual(cand_drop.old_price, 32000)
        self.assertEqual(cand_drop.new_price, 24000)

        # Проверяем текст плашки ЦЕНА В БЮДЖЕТ и Tier 1
        det = monitor.ListingDetail(
            card=dropped_day4,
            description="RTX 4070S 12GB, 32GB DDR5, Ryzen 5 7500F",
            analysis=monitor.analyze_listing(dropped_day4, "RTX 4070S 12GB, 32GB DDR5, Ryzen 5 7500F", trigger="into_budget"),
            trigger="into_budget",
            old_price=32000,
            new_price=24000,
        )
        html_msg, _ = monitor.build_listing_messages(det)
        self.assertIn("📉 ЦЕНА В БЮДЖЕТ (было 32 000 Kč → стало 24 000 Kč)", html_msg)
        self.assertEqual(det.analysis.tier, 1)

        # 4) Уже отправленный лот (sent=True, 22 000 Kč) подешевел на >= 1500 Kč (до 20 000 Kč) на 5-й день
        stored_sent = {
            "last_price": 22000,
            "sent": True,
            "sent_price": 22000,
            "fail_count": 0,
            "first_seen": 1735000000,
            "last_seen": 1735000000,
        }
        sent_drop = make_card("Herní PC RTX 3070", "20 000 Kč", "- [23.12. 2026]", now_prague=self.ref_now)
        cand_sdrop, _ = monitor.evaluate_card_for_processing(sent_drop, stored_sent)
        self.assertIsNotNone(cand_sdrop)
        assert cand_sdrop is not None
        self.assertEqual(cand_sdrop.trigger, "price_drop")

    def test_unrecognized_date_passes_with_warning_nuance(self) -> None:
        card = make_card("Herní PC RTX 3070", "18 000 Kč", "- [neznámé datum]", now_prague=self.ref_now)
        self.assertTrue(card.date.unparsed)
        self.assertIsNone(card.date.age_days)
        cand, _ = monitor.evaluate_card_for_processing(card, None)
        self.assertIsNotNone(cand)
        res = monitor.analyze_listing(card, "RTX 3070 8GB, Ryzen 5 5600")
        self.assertTrue(res.keep)
        self.assertIn("⚠️ дата не распознана", res.nuances)

    def test_legacy_seen_json_migration_and_prefix_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_dir = Path(td)
            legacy_file = tmp_dir / "seen.json"
            new_file = tmp_dir / "seen_ids.json"
            meta_file = tmp_dir / "meta.json"

            legacy_file.write_text(
                json.dumps(["cz:228148173", "sk:198848935", "555666777"]),
                encoding="utf-8",
            )
            meta = monitor.MetaStore(meta_file)
            store = monitor.SeenStore(path=new_file, legacy_path=legacy_file, meta=meta)

            self.assertEqual(len(store), 3)
            self.assertTrue(new_file.exists())

            rec_cz = store.get("CZ", "228148173")
            self.assertIsNotNone(rec_cz)
            assert rec_cz is not None
            self.assertTrue(rec_cz["sent"])

            rec_sk = store.get("SK", "198848935")
            self.assertIsNotNone(rec_sk)
            assert rec_sk is not None
            self.assertTrue(rec_sk["sent"])

            # Ключ без префикса тоже находится по любой площадке
            rec_bare = store.get("CZ", "555666777")
            self.assertIsNotNone(rec_bare)
            assert rec_bare is not None
            self.assertTrue(rec_bare["sent"])

    def test_utf16_truncation_under_940_and_html_escape_safety(self) -> None:
        card = make_card('Herní PC <RTX 4070 & "Top">', "21 500 Kč", now_prague=self.ref_now)
        long_desc = ('Super PC <script>alert("xss")</script> & 100% stav 🔥🚀💻 ' * 35)
        res = monitor.analyze_listing(card, long_desc)
        det = monitor.ListingDetail(card=card, description=long_desc, analysis=res)
        html_caption, plain_fallback = monitor.build_listing_messages(det)

        soup = BeautifulSoup(html_caption, "html.parser")
        self.assertIsNone(soup.find("script"))
        visible_utf16 = monitor.utf16_len(soup.get_text())
        self.assertLessEqual(visible_utf16, monitor.CAPTION_UTF16_LIMIT)
        self.assertIn("Открыть объявление на Bazoš", html_caption)
        self.assertEqual(html_caption.count("<a href="), 2)  # Ссылка сверху И снизу
        self.assertIn(card.url, plain_fallback)

    def test_notification_sound_schedule_by_tier(self) -> None:
        night = dt.datetime(2026, 12, 28, 3, 30, tzinfo=monitor.PRAGUE_TZ)
        day = dt.datetime(2026, 12, 28, 15, 0, tzinfo=monitor.PRAGUE_TZ)

        # Tier 1: всегда со звуком при WAKE_ON_TOP = True
        self.assertFalse(monitor.should_disable_notification(1, now_prague=night))
        self.assertFalse(monitor.should_disable_notification(1, now_prague=day))
        # Tier 2: тихо ночью (00:00–08:00), со звуком днём
        self.assertTrue(monitor.should_disable_notification(2, now_prague=night))
        self.assertFalse(monitor.should_disable_notification(2, now_prague=day))
        # Tier 3: всегда тихо при SILENT_LOW_TIER = True
        self.assertTrue(monitor.should_disable_notification(3, now_prague=day))


if __name__ == "__main__":
    unittest.main()

class DurabilityAndSignalsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ref_now = dt.datetime(2026, 12, 28, 14, 0, tzinfo=monitor.PRAGUE_TZ)

    def test_joined_and_hyphenated_gpu_cpu_tokens(self) -> None:
        card = make_card("Herní PC rtx-3070 / 4070S / 9070xt / 5060ti / arc b580", "24 000 Kč", now_prague=self.ref_now)
        res = monitor.analyze_listing(card, "CPU Core Ultra 7, 7500f, 9600x, 6800xt, 7800xt, 9060xt")
        self.assertTrue(res.keep)
        for expected in ("RTX 3070", "RTX 4070 Super", "RX 9070 XT", "RTX 5060 Ti", "Arc B580", "Core Ultra", "7500F", "9600X", "RX 6800 XT", "RX 7800 XT", "RX 9060 XT"):
            self.assertIn(expected, res.signals)

    def test_reseller_markers_demote_to_tier3_silent(self) -> None:
        card = make_card("Herní PC RTX 4070, Ryzen 5 7600, 32GB DDR5", "26 990 Kč", now_prague=self.ref_now)
        desc = "Nově postavený počítač s ukázkou hratelnosti, kupní smlouva a předávací protokol samozřejmostí."
        res = monitor.analyze_listing(card, desc)
        self.assertTrue(res.keep)
        self.assertTrue(res.is_reseller)
        self.assertEqual(res.tier, 3)

    def test_prune_seen_ids_to_5000_freshest_by_last_seen(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "seen_ids.json"
            store = monitor.SeenStore(path=p, legacy_path=None, max_items=5000)
            for i in range(5050):
                store.upsert("CZ", str(100000 + i), last_price=20000, sent=True, sent_price=20000, now_ts=1700000000 + i)
            store.save()
            reloaded = monitor.SeenStore(path=p, legacy_path=None, max_items=5000)
            self.assertEqual(len(reloaded), 5000)
            self.assertIsNone(reloaded.get("CZ", "100010"))  # Старые вытеснены
            self.assertIsNotNone(reloaded.get("CZ", "105049"))  # Свежие сохранены

    def test_health_alert_on_4th_streak_with_3h_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            meta = monitor.MetaStore(Path(td) / "meta.json")
            alerts: list[tuple[str, int, str]] = []

            class DummySender(monitor.TelegramSender):
                def send_health_alert(self, market_code: str, streak: int, reason: str) -> bool:
                    alerts.append((market_code, streak, reason))
                    return True

            sender = DummySender("tok", "chat", dry_run=False)
            cz = monitor.MARKET_BY_CODE["CZ"]
            for _ in range(3):
                monitor.maybe_trigger_health_alert(cz, "HTTP 403", meta, sender)
            self.assertEqual(len(alerts), 0)

            # 4-й сбой подряд — отправляется ровно 1 алерт
            monitor.maybe_trigger_health_alert(cz, "HTTP 403", meta, sender)
            self.assertEqual(len(alerts), 1)

            # 5-й сбой сразу следом — подавлен 3-часовым кулдауном
            monitor.maybe_trigger_health_alert(cz, "HTTP 403", meta, sender)
            self.assertEqual(len(alerts), 1)
