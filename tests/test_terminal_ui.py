#!/usr/bin/env python3
"""Tests for the separate Space Invaders terminal presentation layer."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
REPO = TESTS_DIR.parent
sys.path.insert(0, str(TESTS_DIR))
sys.path.insert(0, str(REPO))

from test_doctor import DoctorFixture  # noqa: E402
from rtl8126_doctor import __version__  # noqa: E402
import rtl8126_doctor.terminal_ui as terminal_ui  # noqa: E402
from rtl8126_doctor.collect import (  # noqa: E402
    SCAN_STAGE_WEIGHTS,
    SCAN_WORK_TOTAL,
    VERIFICATION_CHECK_COUNT,
    ProgressEvent,
    collect_diagnostic_report,
    verify_diagnostic_report,
)
from rtl8126_doctor.detect import DoctorRoot  # noqa: E402
from rtl8126_doctor.privacy import Redactor  # noqa: E402
from rtl8126_doctor.terminal_ui import (  # noqa: E402
    AlienProjectile,
    BOSS_BITMAP,
    BOOT_DURATION,
    CRAB_FRAMES,
    CursesTerminal,
    Explosion,
    Frame,
    InteractiveApp,
    MARCH_INTERVAL,
    OCTOPUS_FRAMES,
    PLAYER_BUNKER_DAMAGE,
    PLAYER_CANNON_BITMAP,
    PLAYER_DESTRUCTION_FRAMES,
    PauseMenu,
    Projectile,
    SQUID_FRAMES,
    STYLE_GREEN,
    STYLE_RED,
    STYLE_RED_BG,
    STYLE_WHITE,
    SpaceInvadersGame,
    alien_bitmap,
    is_interactive_terminal,
    render_game_frame,
)

FAKE_REPORT = {
    "schema_version": "1.0",
    "tool": {"name": "rtl8126-doctor", "version": __version__, "mode": "diagnose"},
    "generated_at": "2026-12-30T00:00:00Z",
    "privacy": {"redacted": True, "include_sensitive": False, "credentials_collected": False},
    "detection": {
        "status": "AVAILABLE",
        "reason": None,
        "source": "test fixture",
        "rtl8126_adapter_count": 0,
        "interface_count": 0,
    },
    "system": {},
    "adapters": [],
    "interfaces": [],
    "network": {
        "manager": {"available": False, "version": None, "status": "UNAVAILABLE"},
        "devices": {"status": "UNAVAILABLE", "reason": "fixture", "devices": []},
        "default_routes": {"status": "UNAVAILABLE", "reason": "fixture", "default_routes": []},
        "coexistence": {},
    },
    "tcp": {"status": "AVAILABLE", "reason": None},
    "kernel_log": {"status": "AVAILABLE", "reason": None, "events": {}},
    "findings": [
        {
            "severity": "warning",
            "title": "Synthetic warning finding",
            "rule_id": "test.warning",
            "category": "system",
            "status": "confirmed",
            "confidence": "high",
            "evidence": ["synthetic evidence line"],
            "explanation": "Synthetic explanation for the paused findings view.",
            "next_step": "Synthetic next step.",
        }
    ],
    "assessment": {
        "summary": {
            "rtl8126_adapters": 0,
            "interfaces": 0,
            "findings_total": 1,
            "severity_counts": {"critical": 0, "warning": 1, "info": 0},
            "confirmed_count": 1,
            "suspected_count": 0,
        }
    },
    "measurements": {
        "throughput": {"status": "NOT_PERFORMED"},
        "latency": {"status": "NOT_PERFORMED"},
        "packet_loss": {"status": "NOT_PERFORMED"},
        "stability": {"status": "PARTIAL"},
        "cpu_interrupt_bottleneck": {"status": "NOT_PERFORMED"},
    },
}

SCAN_STAGE_EVENTS = (
    ("system information", SCAN_STAGE_WEIGHTS["system"]),
    ("hardware discovery", SCAN_STAGE_WEIGHTS["hardware_discovery"]),
    ("interface check interface-1", SCAN_STAGE_WEIGHTS["interfaces"]),
    ("driver and module checks", SCAN_STAGE_WEIGHTS["drivers"]),
    ("TCP settings", SCAN_STAGE_WEIGHTS["tcp"]),
    ("kernel log", SCAN_STAGE_WEIGHTS["kernel_log"]),
    ("network and routing", SCAN_STAGE_WEIGHTS["network"]),
    ("diagnostic report", SCAN_STAGE_WEIGHTS["report"]),
)


def _scan_event(label: str, weight: int) -> ProgressEvent:
    return ProgressEvent(
        label, phase="scan", earned=weight, total=SCAN_WORK_TOTAL
    )


def _send_scan_progress(app: InteractiveApp, events=SCAN_STAGE_EVENTS) -> None:
    for label, weight in events:
        app.record_progress(_scan_event(label, weight))


def _complete_collection(app: InteractiveApp, report: dict | None = None) -> dict:
    report_data = json.loads(json.dumps(report or FAKE_REPORT))
    _send_scan_progress(app)
    app.diagnostic_finished(report_data)
    verification = verify_diagnostic_report(
        report_data, progress_callback=app.record_progress
    )
    app.verification_finished(verification)
    return verification


def _visual_snapshot(game: SpaceInvadersGame) -> dict:
    projectile = None
    if game.projectile is not None:
        projectile = (
            game.projectile.x, game.projectile.y, game.projectile.target_row,
            game.projectile.target_col, game.projectile.target_top,
        )
    return {
        "frame": render_game_frame(game, game.width, game.height, unicode=True).plain,
        "formation_x": game.formation_x,
        "formation_y": game.formation_y,
        "animation_frame": game.animation_frame,
        "march_timer": game.march_timer,
        "cannon_x": game.cannon_x,
        "fire_cooldown": game.fire_cooldown,
        "alien_shot_timer": game.alien_shot_timer,
        "score": game.score,
        "alive": game.alive_count(),
        "projectile": projectile,
        "active_target": json.loads(json.dumps(game.active_target)),
        "alien_projectiles": [(shot.x_px, shot.y_px) for shot in game.alien_projectiles],
        "explosions": [(e.cx, e.cy, e.elapsed) for e in game.explosions],
        "bunkers": [
            {"x": b.x_px, "y": b.y_px, "pixels": [row[:] for row in b.pixels]}
            for b in game.bunkers
        ],
        "phase": game.phase,
        "boss_hp": game.boss_hp,
        "boss_sway_phase": game.boss_sway_phase,
        "boss_enter_elapsed": game.boss_enter_elapsed,
        "boss_damage_reaction": game.boss_damage_reaction,
        "boss_projectile": (
            (game.boss_projectile.x_px, game.boss_projectile.y_px)
            if game.boss_projectile is not None else None
        ),
        "victory_elapsed": game.victory_elapsed,
        "exit_elapsed": game.exit_elapsed,
    }


def _start_loading(testcase, app):
    testcase.assertEqual(app.mode, "opening")
    app.handle_key("enter")  # PLAY is the primary/default option
    testcase.assertEqual(app.mode, "boot")
    app.tick(BOOT_DURATION + 0.01, app.width, app.height)
    testcase.assertEqual(app.mode, "loading")


def _run_until(testcase, app, predicate, dt: float = 0.1, limit: int = 20000):
    for _ in range(limit):
        app.tick(dt, app.width, app.height)
        if predicate():
            return
    testcase.fail("game state did not reach expected condition")


def _finish_to_main_menu(testcase, app, report: dict | None = None):
    _start_loading(testcase, app)
    _complete_collection(app, report)
    _run_until(testcase, app, lambda: app.menu is not None)
    testcase.assertEqual(app.game.phase, "victory")
    testcase.assertTrue(app.game.finalized)
    return app.menu


class TerminalUIRenderTests(unittest.TestCase):
    def test_space_invaders_composition_colors_bunkers_and_ascii_fallback(self):
        game = SpaceInvadersGame(96, 32)
        self.assertIsNotNone(game.layout)
        self.assertEqual(game.alive_count(), 55)
        self.assertEqual(len(game.layout.bunkers), 4)
        frame = render_game_frame(game, 96, 32, unicode=True)
        text = frame.plain
        self.assertIn("SCORE 00000", text)
        self.assertIn("HI-SCORE 03000", text)
        self.assertIn("LIVES 3", text)
        # Unicode terminals render compact 2x4 Braille pixel sprites, not block glyphs.
        self.assertTrue(any(0x2800 <= ord(ch) <= 0x28FF for ch in text))
        self.assertNotIn("█", text)
        self.assertNotIn("TERMINAL TOO SMALL", text)
        # Five alien rows and four bunker formations are visibly present.
        white_cells = sum(
            1 for row in frame.styles for style in row if style == STYLE_WHITE
        )
        green_cells = sum(
            1 for row in frame.styles for style in row if style == STYLE_GREEN
        )
        self.assertGreater(white_cells, 200)
        self.assertGreater(green_cells, 80)
        layout = game.layout
        for bx, by in layout.bunkers:
            bunker_pixels = [
                frame.lines[y][x]
                for y in range(by, by + layout.bunker_h)
                for x in range(bx, bx + layout.bunker_w)
                if frame.styles[y][x] == STYLE_GREEN and frame.lines[y][x] != " "
            ]
            self.assertGreater(len(bunker_pixels), 10)
        cannon_pixels = [
            frame.lines[y][x]
            for y in range(layout.cannon_y, layout.cannon_y + layout.cannon_h)
            for x in range(layout.width)
            if frame.styles[y][x] == STYLE_GREEN and frame.lines[y][x] != " "
        ]
        self.assertGreaterEqual(len(cannon_pixels), 8)
        # ASCII/no-Unicode terminal fallback uses terminal-compatible glyphs.
        ascii_frame = render_game_frame(game, 96, 32, unicode=False)
        self.assertIn("#", ascii_frame.plain)
        self.assertNotIn("█", ascii_frame.plain)
        self.assertIn("-", ascii_frame.plain)
        # Smaller terminals use the compact composition while keeping all four bunkers.
        compact = SpaceInvadersGame(80, 24)
        self.assertIsNotNone(compact.layout)
        self.assertTrue(compact.layout.compact)
        compact_frame = render_game_frame(compact, 80, 24, unicode=False)
        self.assertIn("SCORE 00000", compact_frame.plain)
        self.assertEqual(len(compact.layout.bunkers), 4)
        # Too-small terminals get an explicit resize message instead of a crash.
        tiny_frame = render_game_frame(SpaceInvadersGame(96, 32), 60, 20, unicode=True)
        self.assertIn("TERMINAL TOO SMALL", tiny_frame.plain)
        self.assertIn("Resize to at least 78x24", tiny_frame.plain)

    def test_original_alien_silhouettes_have_two_frames_and_correct_row_mapping(self):
        expected = (
            (SQUID_FRAMES, 8, (0,)),
            (CRAB_FRAMES, 11, (1, 2)),
            (OCTOPUS_FRAMES, 12, (3, 4)),
        )
        for frames, width, rows in expected:
            self.assertEqual(len(frames), 2)
            self.assertNotEqual(frames[0], frames[1])
            for frame in frames:
                self.assertEqual(len(frame), 8)
                for row in frame:
                    self.assertEqual(len(row), width)
                    self.assertTrue(set(row) <= {"#", "."})
        self.assertEqual(alien_bitmap(0, 0), SQUID_FRAMES[0])
        self.assertEqual(alien_bitmap(0, 1), SQUID_FRAMES[1])
        for row in (1, 2):
            self.assertEqual(alien_bitmap(row, 0), CRAB_FRAMES[0])
            self.assertEqual(alien_bitmap(row, 1), CRAB_FRAMES[1])
        for row in (3, 4):
            self.assertEqual(alien_bitmap(row, 0), OCTOPUS_FRAMES[0])
            self.assertEqual(alien_bitmap(row, 1), OCTOPUS_FRAMES[1])
        # Preview inspection sizes keep the complete 5x11 formation and four bunkers.
        for width, height, compact, form_w, form_h in (
            (120, 35, False, 86, 18),
            (80, 24, True, 76, 14),
        ):
            game = SpaceInvadersGame(width, height)
            self.assertEqual(game.layout.compact, compact)
            self.assertEqual(game.layout.cols, 11)
            self.assertEqual(game.layout.rows, 5)
            self.assertEqual(game.layout.formation_width, form_w)
            self.assertEqual(game.layout.formation_height, form_h)
            self.assertEqual(len(game.layout.bunkers), 4)
            frame = render_game_frame(game, width, height, unicode=True)
            self.assertEqual(len(frame.lines), height)
            self.assertTrue(any(0x2800 <= ord(ch) <= 0x28FF for ch in frame.plain))
            self.assertNotIn("█", frame.plain)

    def test_player_cannon_artwork_and_overlay_color_mapping(self):
        self.assertEqual(len(PLAYER_CANNON_BITMAP), 8)
        self.assertEqual({len(row) for row in PLAYER_CANNON_BITMAP}, {16})
        lit_per_row = [row.count("#") for row in PLAYER_CANNON_BITMAP]
        self.assertEqual(lit_per_row, [1, 3, 3, 5, 9, 11, 13, 13])
        self.assertEqual(max(lit_per_row), 13)
        self.assertTrue(all(set(row) <= {"#", "."} for row in PLAYER_CANNON_BITMAP))
        self.assertEqual(len(PLAYER_DESTRUCTION_FRAMES), 4)
        self.assertEqual(len(set(PLAYER_DESTRUCTION_FRAMES)), 4)
        for frame in PLAYER_DESTRUCTION_FRAMES:
            self.assertEqual(len(frame), 8)
            self.assertEqual({len(row) for row in frame}, {16})

        for width, height in ((120, 35), (80, 24)):
            with self.subTest(size=(width, height)):
                game = SpaceInvadersGame(width, height)
                layout = game.layout
                frame = render_game_frame(game, width, height, unicode=True)
                # Upper HUD region: red overlay band with white scoreboard text.
                self.assertTrue(all(style == STYLE_RED_BG for style in frame.styles[0]))
                self.assertIn("SCORE 00000", frame.lines[0])
                self.assertIn("HI-SCORE 03000", frame.lines[0])
                self.assertIn("LIVES 3", frame.lines[0])
                # Alien rows remain white.
                for cell_y in range(layout.initial_y, layout.initial_y + layout.sprite_h):
                    self.assertTrue(
                        any(
                            frame.styles[cell_y][cell_x] == STYLE_WHITE
                            and frame.lines[cell_y][cell_x] != " "
                            for cell_x in range(width)
                        )
                    )
                # Lower screen: cannon, defensive bunkers, and ground are green.
                for bx, by in layout.bunkers:
                    self.assertTrue(
                        any(
                            frame.styles[y][x] == STYLE_GREEN
                            and frame.lines[y][x] != " "
                            for y in range(by, by + layout.bunker_h)
                            for x in range(bx, bx + layout.bunker_w)
                        )
                    )
                self.assertTrue(
                    any(
                        frame.styles[y][x] == STYLE_GREEN
                        and frame.lines[y][x] != " "
                        for y in range(layout.cannon_y, layout.cannon_y + layout.cannon_h)
                        for x in range(width)
                    )
                )
                self.assertTrue(
                    all(frame.styles[layout.ground_y][x] == STYLE_GREEN for x in range(1, width - 1))
                )

        # Overlay color follows vertical screen position for moving/hit elements.
        game = SpaceInvadersGame(120, 35)
        layout = game.layout
        game.projectile = Projectile(x=31.0, y=30.0, target_row=4, target_col=5, target_top=29)
        low = render_game_frame(game, 120, 35, unicode=True)
        sx, sy = int(round(game.projectile.x * 2)), int(round(game.projectile.y * 4))
        self.assertEqual(low.styles[sy // 4][sx // 2], STYLE_GREEN)
        game.projectile.y = 15.0
        mid = render_game_frame(game, 120, 35, unicode=True)
        sx, sy = int(round(game.projectile.x * 2)), int(round(game.projectile.y * 4))
        self.assertEqual(mid.styles[sy // 4][sx // 2], STYLE_WHITE)
        game.projectile.y = 2.0
        high = render_game_frame(game, 120, 35, unicode=True)
        sx, sy = int(round(game.projectile.x * 2)), int(round(game.projectile.y * 4))
        self.assertEqual(high.styles[sy // 4][sx // 2], STYLE_RED)
        game.projectile = None
        game.explosions = [Explosion(cx=31 * 2, cy=layout.initial_y * 4 + 4)]
        red_burst = render_game_frame(game, 120, 35, unicode=True)
        self.assertTrue(
            any(style == STYLE_RED for row in red_burst.styles[1:4] for style in row)
        )
        game.explosions = [Explosion(cx=31 * 2, cy=layout.bunkers[0][1] * 4 + 4)]
        green_burst = render_game_frame(game, 120, 35, unicode=True)
        self.assertTrue(
            any(style == STYLE_GREEN for row in green_burst.styles[layout.bunkers[0][1]:] for style in row)
        )

    def test_alien_march_descends_and_projectile_hit_explosion_removes_alien(self):
        game = SpaceInvadersGame(96, 32)
        layout = game.layout
        start_x, start_y = game.formation_x, game.formation_y
        self.assertEqual(game.animation_frame, 0)
        game.advance(MARCH_INTERVAL + 0.001)
        self.assertNotEqual(game.formation_x, start_x)
        self.assertEqual(game.animation_frame, 1)
        for _ in range(100):
            game.advance(MARCH_INTERVAL + 0.001)
            if game.formation_y > start_y:
                break
        self.assertGreater(game.formation_y, start_y)
        self.assertLessEqual(game.formation_y, layout.max_y)

        game = SpaceInvadersGame(96, 32)
        game.record_progress("system information")
        self.assertEqual(game.pending_shots, 1)
        self.assertEqual(game.alive_count(), 55)
        projectile_seen = False
        for _ in range(50):
            game.advance(0.02)
            if game.projectile is not None:
                projectile_seen = True
                frame = render_game_frame(game, 96, 32, unicode=True)
                shot_x = int(round(game.projectile.x * 2))
                shot_y = int(round(game.projectile.y * 4))
                shot_cell = frame.lines[shot_y // 4][shot_x // 2]
                self.assertTrue(0x2800 <= ord(shot_cell) <= 0x28FF)
                # A newly fired shot is inside the lower green overlay region.
                self.assertEqual(frame.styles[shot_y // 4][shot_x // 2], STYLE_GREEN)
                self.assertEqual(game.alive_count(), 55)
                break
        self.assertTrue(projectile_seen)
        for _ in range(100):
            game.advance(0.02)
            if game.alive_count() == 54:
                break
        self.assertEqual(game.alive_count(), 54)
        self.assertEqual(game.score, 10)
        self.assertEqual(game.progress_events, ["system information"])
        self.assertEqual(game.pending_shots, 0)
        self.assertTrue(game.explosions)
        explosion = game.explosions[0]
        explosion_frame = render_game_frame(game, 96, 32, unicode=True)
        # The pixel burst occupies Braille cells around the hit position.
        self.assertTrue(
            any(
                0x2800 <= ord(explosion_frame.lines[y][x]) <= 0x28FF
                for y in range(explosion.cy // 4 - 1, explosion.cy // 4 + 2)
                for x in range(explosion.cx // 2 - 2, explosion.cx // 2 + 3)
                if 0 <= y < len(explosion_frame.lines)
                and 0 <= x < len(explosion_frame.lines[0])
            )
        )
        for _ in range(30):
            game.advance(0.05)
        self.assertEqual(game.explosions, [])

    @staticmethod
    def _player_shot_under_bunker(game, bunker, local_x, target_row=0, target_col=0):
        layout = game.layout
        target_top = game.formation_y + target_row * (layout.sprite_h + layout.gap_y)
        return Projectile(
            x=(bunker.x_px + local_x) / 2.0,
            y=(bunker.y_px + bunker.height + 8) / 4.0,
            target_row=target_row,
            target_col=target_col,
            target_top=target_top,
        )

    def test_intact_bunker_stops_player_projectile_and_takes_progressive_damage(self):
        for width, height in ((120, 35), (80, 24)):
            with self.subTest(size=(width, height)):
                game = SpaceInvadersGame(width, height)
                game.alien_shot_timer = -10000.0  # isolate player-shot bunker collision
                layout = game.layout
                bunker = game.bunkers[0]
                local_x = bunker.width // 2
                abs_x = bunker.x_px + local_x
                before_alive = game.alive_count()
                before_score = game.score
                before_intact = bunker.intact_pixels()
                # The arch cutout has empty pixels below the solid top section.
                lowest_solid = max(
                    y for y in range(bunker.height) if bunker.pixels[y][local_x]
                )
                self.assertLess(lowest_solid, bunker.height - 1)

                game.projectile = self._player_shot_under_bunker(game, bunker, local_x)
                for _ in range(100):
                    game.advance(0.02)
                    if game.projectile is None:
                        break
                self.assertIsNone(game.projectile)
                self.assertEqual(game.alive_count(), before_alive)
                self.assertEqual(game.score, before_score)
                self.assertLess(bunker.intact_pixels(), before_intact)
                # First impact is on the actual lowest solid pixel, not the
                # rectangular bounding box or the empty arch cutout.
                self.assertFalse(bunker.intact_at(abs_x, bunker.y_px + lowest_solid))
                self.assertFalse(
                    any(
                        bunker.intact_at(abs_x, bunker.y_px + y)
                        for y in range(lowest_solid + 1, bunker.height)
                    )
                )

                hits = 1
                passed = False
                while hits < 12:
                    intact_before = bunker.intact_pixels()
                    game.projectile = self._player_shot_under_bunker(game, bunker, local_x)
                    for _ in range(100):
                        game.advance(0.02)
                        if game.projectile is None:
                            break
                        if game.projectile.y * 4 < bunker.y_px:
                            passed = True
                            game.projectile = None
                            break
                    if passed:
                        break
                    self.assertLess(bunker.intact_pixels(), intact_before)
                    hits += 1
                self.assertTrue(passed and hits >= 2)
                self.assertFalse(
                    any(bunker.intact_at(abs_x, bunker.y_px + y) for y in range(bunker.height))
                )

    def test_alien_projectile_damages_bunker_and_renders_at_preview_sizes(self):
        game = SpaceInvadersGame(120, 35)
        game.alien_shot_timer = -10000.0
        before = game.bunkers[0].intact_pixels()
        self.assertTrue(game._spawn_alien_shot())
        self.assertEqual(len(game.alien_projectiles), 1)
        for _ in range(200):
            game.advance(0.02)
            if not game.alien_projectiles:
                break
        self.assertEqual(game.alien_projectiles, [])
        self.assertLess(game.bunkers[0].intact_pixels(), before)

        for width, height in ((120, 35), (80, 24)):
            with self.subTest(size=(width, height)):
                game = SpaceInvadersGame(width, height)
                before_frame = render_game_frame(game, width, height, unicode=True)
                layout = game.layout

                def green_bunker_pixels(frame):
                    count = 0
                    for bx, by in layout.bunkers:
                        for y in range(by, by + layout.bunker_h):
                            for x in range(bx, bx + layout.bunker_w):
                                char = frame.lines[y][x]
                                if frame.styles[y][x] == STYLE_GREEN and 0x2800 <= ord(char) <= 0x28FF:
                                    count += (ord(char) - 0x2800).bit_count()
                    return count

                before_count = green_bunker_pixels(before_frame)
                bunker = game.bunkers[0]
                removed = bunker.damage_at(
                    bunker.x_px + bunker.width // 2,
                    bunker.y_px + 1,
                    PLAYER_BUNKER_DAMAGE,
                )
                self.assertGreater(removed, 0)
                after_frame = render_game_frame(game, width, height, unicode=True)
                after_count = green_bunker_pixels(after_frame)
                self.assertLess(after_count, before_count)
                self.assertGreater(after_count, 0)
                self.assertNotEqual(before_frame.lines, after_frame.lines)
                self.assertEqual(len(game.bunkers), 4)

    def test_resize_preserves_bunker_damage_and_inflight_earned_shots(self):
        game = SpaceInvadersGame(120, 35)
        game.alien_shot_timer = -10000.0
        # Damage bunker pixels; compact/too-small round trips must preserve the
        # actual damaged mask instead of rebuilding fresh bunkers.
        bunker = game.bunkers[0]
        damage_center = None
        for y in range(bunker.height):
            for x in range(bunker.width):
                if bunker.intact_at(bunker.x_px + x, bunker.y_px + y):
                    damage_center = (bunker.x_px + x, bunker.y_px + y)
                    break
            if damage_center:
                break
        self.assertIsNotNone(damage_center)
        bunker.damage_at(*damage_center, PLAYER_BUNKER_DAMAGE)
        damaged_counts = [item.intact_pixels() for item in game.bunkers]
        for width, height in ((80, 24), (60, 20), (110, 34), (120, 35)):
            game.resize(width, height)
            self.assertEqual(
                [item.intact_pixels() for item in game.bunkers],
                damaged_counts,
            )

        # Complete all scan work, then resize while the shot that will kill the
        # final alien is in flight but diagnostic collection is already marked
        # done.  That earned shot must remain queued rather than deadlocking.
        _send_scan_progress(game)
        game.mark_diagnostic_done()
        for _ in range(5000):
            game.advance(0.02)
            if game.alive_count() == 1 and (
                game.active_target is not None or game.projectile is not None
            ):
                break
        self.assertEqual(game.alive_count(), 1)
        self.assertTrue(game.active_target is not None or game.projectile is not None)
        pending_before = game.pending_shots
        game.resize(80, 24)
        self.assertEqual(game.pending_shots, pending_before + 1)
        self.assertIsNone(game.active_target)
        self.assertIsNone(game.projectile)
        game.resize(60, 20)
        game.resize(120, 35)
        for _ in range(5000):
            game.advance(0.02)
            if game.phase != "scan":
                break
        self.assertEqual(game.alive_count(), 0)
        self.assertEqual(game.pending_shots, 0)
        self.assertEqual(game.phase, "boss_enter")
        self.assertEqual(game.bunkers, [])

    def test_resize_preserves_queued_boss_damage_for_inflight_projectile(self):
        game = SpaceInvadersGame(120, 35)
        game.alien_shot_timer = -10000.0
        _send_scan_progress(game)
        game.mark_diagnostic_done()
        for _ in range(5000):
            game.advance(0.02)
            if game.phase == "boss":
                break
        self.assertEqual(game.phase, "boss")
        game.record_progress(
            ProgressEvent(
                "verification queued hit",
                phase="verify",
                earned=1,
                total=VERIFICATION_CHECK_COUNT,
                ok=True,
                check_id="queued-hit",
                detail="ok",
            )
        )
        for _ in range(500):
            game.advance(0.01)
            if game.boss_projectile is not None:
                break
        self.assertIsNotNone(game.boss_projectile)
        self.assertEqual(game.boss_pending_damage, 0)
        game.resize(80, 24)
        self.assertIsNone(game.boss_projectile)
        self.assertEqual(game.boss_pending_damage, 1)
        self.assertEqual(game.boss_hp, VERIFICATION_CHECK_COUNT)
        for _ in range(1000):
            game.advance(0.02)
            if game.boss_hp < VERIFICATION_CHECK_COUNT:
                break
        self.assertEqual(game.boss_hp, VERIFICATION_CHECK_COUNT - 1)

    def test_scan_weighted_progress_queues_shots_and_slow_work_is_honest(self):
        game = SpaceInvadersGame(120, 35)
        game.alien_shot_timer = -10000.0
        game.record_progress(_scan_event("system information", 80))
        # 80/1000 of the real work maps to floor(80 * 55 / 1000) = 4 shots.
        self.assertEqual(game.scan_work_completed, 80)
        self.assertEqual(game.pending_shots, 4)
        self.assertEqual(game.alive_count(), 55)
        self.assertEqual(game.progress_events, ["system information"])

        # Slow operation: only those 4 earned shots ever fire when no more
        # diagnostic work completes; the rest of the formation stays alive.
        for _ in range(1000):
            game.advance(0.05)
        self.assertEqual(game.alive_count(), 51)
        self.assertEqual(game.pending_shots, 0)
        self.assertEqual(game.phase, "scan")

        # A rapid burst of callback events queues shots but does not eliminate
        # the formation instantly or fire faster than the controlled cadence.
        game = SpaceInvadersGame(120, 35)
        game.alien_shot_timer = -10000.0
        _send_scan_progress(game)
        self.assertEqual(game.scan_work_completed, SCAN_WORK_TOTAL)
        self.assertEqual(game.scan_shots_earned, 55)
        self.assertEqual(game.pending_shots, 55)
        self.assertEqual(game.alive_count(), 55)
        for _ in range(5):
            game.advance(0.05)
        self.assertGreaterEqual(game.alive_count(), 52)
        self.assertGreater(game.pending_shots, 0)

        # The final alien is held until diagnostic collection reports done.
        game = SpaceInvadersGame(120, 35)
        game.alien_shot_timer = -10000.0
        _send_scan_progress(game)
        for _ in range(3000):
            game.advance(0.05)
            if game.alive_count() <= 1 and game.pending_shots > 0 and game.projectile is None:
                break
        self.assertEqual(game.alive_count(), 1)
        self.assertEqual(game.phase, "scan")
        game.advance(5.0)
        self.assertEqual(game.alive_count(), 1)
        game.mark_diagnostic_done()
        for _ in range(200):
            game.advance(0.05)
            if game.phase != "scan":
                break
        self.assertEqual(game.alive_count(), 0)
        self.assertEqual(game.phase, "boss_enter")
        self.assertEqual(game.bunkers, [])
        self.assertTrue(game.bunkers_removed)

    def test_boss_design_hp_mapping_verification_and_victory(self):
        game = SpaceInvadersGame(120, 35)
        game.alien_shot_timer = -10000.0
        layout = game.layout
        old_bunker_rows = [
            (by, by + layout.bunker_h) for _, by in layout.bunkers
        ]
        _send_scan_progress(game)
        game.mark_diagnostic_done()
        for _ in range(3000):
            game.advance(0.05)
            if game.phase != "scan":
                break
        self.assertEqual(game.phase, "boss_enter")
        self.assertEqual(game.bunkers, [])
        self.assertEqual(game.boss_max_hp, VERIFICATION_CHECK_COUNT)
        self.assertEqual(game.boss_hp, VERIFICATION_CHECK_COUNT)
        boss_enter_frame = render_game_frame(game, 120, 35, unicode=True)
        self.assertIn("BOSS HP [", boss_enter_frame.plain)
        self.assertIn("]", boss_enter_frame.plain)
        self.assertEqual(boss_enter_frame.plain.count("#"), 8)
        # No green bunker pixels remain in the old defensive-shield rows.
        for y0, y1 in old_bunker_rows:
            for y in range(y0, y1):
                self.assertFalse(
                    any(style == STYLE_GREEN for style in boss_enter_frame.styles[y])
                )
        self.assertEqual(len(BOSS_BITMAP), 16)
        self.assertEqual({len(row) for row in BOSS_BITMAP}, {32})
        self.assertTrue(any(0x2800 <= ord(ch) <= 0x28FF for ch in boss_enter_frame.plain))

        for _ in range(100):
            game.advance(0.05)
            if game.phase == "boss":
                break
        self.assertEqual(game.phase, "boss")
        # No verification events: boss HP cannot decrease.
        for _ in range(50):
            game.advance(0.05)
        self.assertEqual(game.boss_hp, VERIFICATION_CHECK_COUNT)
        self.assertEqual(game.boss_pending_damage, 0)

        # Successful verification checks queue damage rather than reducing HP
        # until the cannon actually fires and the projectile hits the boss.
        for index in range(3):
            game.record_progress(
                ProgressEvent(
                    f"verification {index}", phase="verify", earned=1,
                    total=VERIFICATION_CHECK_COUNT, ok=True,
                    check_id=f"check-{index}", detail="ok",
                )
            )
        self.assertEqual(game.boss_pending_damage, 3)
        self.assertEqual(game.boss_hp, VERIFICATION_CHECK_COUNT)
        for _ in range(500):
            game.advance(0.02)
            if game.boss_hp < VERIFICATION_CHECK_COUNT:
                break
        self.assertEqual(game.boss_hp, VERIFICATION_CHECK_COUNT - 1)
        self.assertEqual(game.boss_hit_count, 1)
        for index in range(3, VERIFICATION_CHECK_COUNT):
            game.record_progress(
                ProgressEvent(
                    f"verification {index}", phase="verify", earned=1,
                    total=VERIFICATION_CHECK_COUNT, ok=True,
                    check_id=f"check-{index}", detail="ok",
                )
            )
        # Without the verification completion result, the final HP segment is
        # never removed and no victory can start.
        for _ in range(1000):
            game.advance(0.05)
            if game.boss_hp <= 1:
                break
        self.assertEqual(game.boss_hp, 1)
        self.assertEqual(game.phase, "boss")
        self.assertFalse(game.finalized)
        game.verification_finished(
            {"ok": True, "total": VERIFICATION_CHECK_COUNT, "passed": VERIFICATION_CHECK_COUNT,
             "checks": [], "failures": []}
        )
        for _ in range(500):
            game.advance(0.05)
            if game.phase == "victory":
                break
        self.assertEqual(game.boss_hp, 0)
        self.assertEqual(game.phase, "victory")
        victory_frame = render_game_frame(game, 120, 35, unicode=True)
        self.assertIn("SCAN COMPLETE", victory_frame.plain)
        for _ in range(200):
            game.advance(0.05)
            if game.finalized:
                break
        self.assertTrue(game.finalized)

    def test_missed_boss_projectile_requeues_earned_verification_hit(self):
        game = SpaceInvadersGame(120, 35)
        game.alien_shot_timer = -10000.0
        _send_scan_progress(game)
        game.mark_diagnostic_done()
        for _ in range(3000):
            game.advance(0.05)
            if game.phase == "boss":
                break
        self.assertEqual(game.phase, "boss")
        game.record_progress(
            ProgressEvent(
                "verification hit",
                phase="verify",
                earned=1,
                total=VERIFICATION_CHECK_COUNT,
                ok=True,
                check_id="miss-check",
                detail="ok",
            )
        )
        for _ in range(500):
            game.advance(0.01)
            if game.boss_projectile is not None:
                break
        self.assertIsNotNone(game.boss_projectile)
        self.assertEqual(game.boss_pending_damage, 0)
        # Force a horizontal miss; the earned hit must return to the queue.
        top = game._boss_top_px(game.layout, include_entry=False)
        game.boss_projectile.x_px = -1000.0
        game.boss_projectile.y_px = float(top + 1)
        game.advance(0.02)
        self.assertIsNone(game.boss_projectile)
        self.assertEqual(game.boss_pending_damage, 1)
        self.assertEqual(game.boss_hp, VERIFICATION_CHECK_COUNT)
        for _ in range(1000):
            game.advance(0.02)
            if game.boss_hp < VERIFICATION_CHECK_COUNT:
                break
        self.assertEqual(game.boss_hp, VERIFICATION_CHECK_COUNT - 1)
        self.assertEqual(game.boss_pending_damage, 0)

    def test_resize_preserves_state_and_updates_layout(self):
        game = SpaceInvadersGame(96, 32)
        game.record_progress("system information")
        game.advance(0.1)
        alive = game.alive_count()
        score = game.score
        events = list(game.progress_events)
        game.resize(80, 24)
        self.assertTrue(game.layout.compact)
        self.assertEqual(game.alive_count(), alive)
        self.assertEqual(game.score, score)
        self.assertEqual(game.progress_events, events)
        frame = render_game_frame(game, 80, 24, unicode=True)
        self.assertEqual(len(frame.lines), 24)
        game.resize(60, 20)
        self.assertIsNone(game.layout)
        self.assertEqual(game.alive_count(), alive)
        self.assertEqual(game.progress_events, events)
        frame = render_game_frame(game, 60, 20, unicode=True)
        self.assertIn("TERMINAL TOO SMALL", frame.plain)
        game.resize(100, 34)
        self.assertIsNotNone(game.layout)
        self.assertEqual(game.alive_count(), alive)
        self.assertEqual(game.progress_events, events)
        frame = render_game_frame(game, 100, 34, unicode=True)
        self.assertIn("SCORE", frame.plain)


class TerminalUIInteractionTests(unittest.TestCase):
    def test_diagnostic_progress_callback_comes_from_completed_collector_work(self):
        fixture = DoctorFixture()
        try:
            fixture.add_adapter("0000:01:00.0", iface="enp1s0", driver="r8169")
            fixture.cmd_file.write_text(json.dumps(fixture.commands), encoding="utf-8")
            env = {
                "PATH": str(fixture.bin),
                "RTL8126_DOCTOR_ROOT": str(fixture.root),
                "DOCTOR_FAKE_COMMANDS": str(fixture.cmd_file),
                "USER": fixture.user,
                "LOGNAME": fixture.user,
                "HOME": fixture.home,
                "LC_ALL": "C",
                "LANG": "C",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            events = []
            verification_events = []
            with mock.patch.dict(os.environ, env, clear=False):
                root = DoctorRoot()
                report = collect_diagnostic_report(
                    root,
                    Redactor(root),
                    False,
                    progress_callback=events.append,
                    run_verification=False,
                )
                self.assertEqual(report["schema_version"], "1.0")
                self.assertIn("findings", report)
                self.assertIn("assessment", report)
                self.assertEqual(events[0], "system information")
                self.assertIn("hardware discovery", events)
                self.assertIn("driver and module checks", events)
                self.assertIn("TCP settings", events)
                self.assertIn("kernel log", events)
                self.assertIn("network and routing", events)
                self.assertEqual(events[-1], "diagnostic report")
                self.assertTrue(any(event.startswith("interface check ") for event in events))
                scan_events = [event for event in events if getattr(event, "phase", None) == "scan"]
                self.assertEqual(len(scan_events), len(events))
                self.assertEqual(sum(event.earned for event in scan_events), SCAN_WORK_TOTAL)
                self.assertTrue(all(event.total == SCAN_WORK_TOTAL for event in scan_events))
                verification = verify_diagnostic_report(
                    report, progress_callback=verification_events.append
                )
                self.assertTrue(verification["ok"], verification["failures"])
                self.assertEqual(verification["total"], VERIFICATION_CHECK_COUNT)
                self.assertEqual(len(verification_events), VERIFICATION_CHECK_COUNT)
                self.assertTrue(all(event.phase == "verify" for event in verification_events))
                self.assertEqual(
                    sum(1 for event in verification_events if event.ok),
                    VERIFICATION_CHECK_COUNT,
                )
                # A broken presentation callback must never affect diagnostics.
                report_again = collect_diagnostic_report(
                    root,
                    Redactor(root),
                    False,
                    progress_callback=lambda _label: (_ for _ in ()).throw(RuntimeError("ui error")),
                )
                self.assertEqual(report_again["schema_version"], "1.0")

                # The final scan work unit is credited only after findings and
                # assessment have been assembled into the report.
                import rtl8126_doctor.interpret as interpret_module

                order = []
                real_interpret = interpret_module.interpret

                def tracked_interpret(report_data):
                    order.append("interpret")
                    return real_interpret(report_data)

                with mock.patch.object(
                    interpret_module, "interpret", side_effect=tracked_interpret
                ):
                    collect_diagnostic_report(
                        root,
                        Redactor(root),
                        False,
                        progress_callback=lambda event: order.append(str(event)),
                        run_verification=False,
                    )
                self.assertLess(
                    order.index("interpret"), order.index("diagnostic report")
                )
        finally:
            fixture.cleanup()

    def test_opening_screen_play_boot_flow_and_exit_destruction(self):
        calls = {"plan": 0, "repair": 0}

        def forbidden_plan():
            calls["plan"] += 1
            return {"status": "ERROR", "error": "must not run"}

        def forbidden_repair(_candidate):
            calls["repair"] += 1
            return {"status": "ERROR", "error": "must not run"}

        app = InteractiveApp(
            120, 35, plan_loader=forbidden_plan, repair_runner=forbidden_repair
        )
        opening = app.render()
        text = opening.plain
        self.assertEqual(app.mode, "opening")
        for required in (
            "RTL8126 DOCTOR",
            "NETWORK DIAGNOSTICS",
            "& REPAIR",
            "> PLAY",
            "Start network scan and diagnostics",
            "EXIT",
            "Press ENTER to select",
        ):
            self.assertIn(required, text)
        self.assertNotIn("SCORE 00000", text)

        # No diagnostics or repair callbacks are accepted before PLAY.
        app.record_progress("system information")
        app.diagnostic_finished(json.loads(json.dumps(FAKE_REPORT)))
        self.assertEqual(app.game.progress_events, [])
        self.assertIsNone(app.report)
        self.assertEqual(calls, {"plan": 0, "repair": 0})

        app.handle_key("down")
        self.assertEqual(app.opening_selected, 1)
        self.assertIn("> EXIT", app.render().plain)
        app.handle_key("up")
        self.assertEqual(app.opening_selected, 0)
        app.handle_key("enter")
        self.assertEqual(app.mode, "boot")
        boot = app.render()
        for required in (
            "RTL8126 DOCTOR",
            "NETWORK DIAGNOSTICS & REPAIR",
            "Initializing system...",
            "Preparing network scan...",
        ):
            self.assertIn(required, boot.plain)
        self.assertNotIn("SCORE 00000", boot.plain)
        # Boot screen accepts no fake progress; diagnostic events remain ignored.
        app.record_progress("too early")
        self.assertEqual(app.game.progress_events, [])
        app.tick(BOOT_DURATION / 2.0, 120, 35)
        self.assertEqual(app.mode, "boot")
        app.tick(BOOT_DURATION, 120, 35)
        self.assertEqual(app.mode, "loading")
        self.assertIn("SCORE 00000", app.render().plain)
        self.assertIn("> PLAY", opening.plain)
        app.record_progress("system information")
        self.assertEqual(app.game.progress_events, ["system information"])
        self.assertEqual(calls, {"plan": 0, "repair": 0})

        # Selecting EXIT on the opening screen runs the destruction sequence
        # and closes cleanly without diagnostics or repair.
        exit_app = InteractiveApp(80, 24)
        exit_app.handle_key("down")
        self.assertEqual(exit_app.opening_selected, 1)
        exit_app.handle_key("enter")
        self.assertEqual(exit_app.mode, "exit")
        self.assertTrue(exit_app.game.exit_active)
        self.assertNotIn("GAME OVER", exit_app.render().plain)
        for _ in range(30):
            exit_app.tick(0.1, 80, 24)
            if exit_app.mode == "game_over":
                break
        self.assertEqual(exit_app.mode, "game_over")
        self.assertIn("GAME OVER", exit_app.render().plain)
        for _ in range(30):
            exit_app.tick(0.1, 80, 24)
            if exit_app.mode == "finished":
                break
        self.assertEqual(exit_app.mode, "finished")
        self.assertEqual(exit_app.exit_code, 0)
        self.assertEqual(calls, {"plan": 0, "repair": 0})

    def test_pause_freezes_current_game_state_and_resume_preserves_it(self):
        app = InteractiveApp(96, 32)
        _start_loading(self, app)
        app.record_progress("system information")
        for _ in range(100):
            app.tick(0.02, 96, 32)
            if app.game.projectile is not None:
                break
        self.assertIsNotNone(app.game.projectile)
        before = (
            app.game.formation_x,
            app.game.formation_y,
            app.game.alive_count(),
            app.game.score,
            app.game.projectile.x,
            app.game.projectile.y,
        )
        app.menu = PauseMenu(prompt="Paused test", options=["Continue"], body=["Frozen game"])
        app.mode = "menu"
        for _ in range(5):
            app.tick(1.0, 96, 32)
        after_pause = (
            app.game.formation_x,
            app.game.formation_y,
            app.game.alive_count(),
            app.game.score,
            app.game.projectile.x,
            app.game.projectile.y,
        )
        self.assertEqual(after_pause, before)
        self.assertIn("PAUSED", app.render().plain)
        app.menu = None
        app.mode = "loading"
        app.tick(0.1, 96, 32)
        resumed = (
            app.game.formation_x,
            app.game.formation_y,
            app.game.alive_count(),
            app.game.score,
            app.game.projectile.x if app.game.projectile else None,
            app.game.projectile.y if app.game.projectile else None,
        )
        self.assertNotEqual(resumed, before)

    def test_pause_resize_does_not_touch_scene_until_resume(self):
        app = InteractiveApp(120, 35)
        _start_loading(self, app)
        app.record_progress(_scan_event("system information", 80))
        for _ in range(200):
            app.tick(0.05, 120, 35)
            if app.game.projectile is not None:
                break
        self.assertIsNotNone(app.game.projectile)
        app.menu = PauseMenu(prompt="Paused test", options=["Continue"], body=["Frozen game"])
        app.mode = "menu"
        before = _visual_snapshot(app.game)
        pending_before = app.game.pending_shots

        # A terminal resize while paused changes the menu size but must not
        # cancel shots, clear effects or otherwise touch the frozen game.
        app.tick(1.0, 80, 24)
        self.assertEqual((app.width, app.height), (80, 24))
        self.assertEqual(_visual_snapshot(app.game), before)
        self.assertEqual(app.game.pending_shots, pending_before)
        self.assertEqual(len(app.render().lines), 24)
        self.assertIn("PAUSED", app.render().plain)

        # Resume applies the pending size, then gameplay continues normally.
        app.menu = None
        app.mode = "loading"
        app.tick(0.05, 80, 24)
        self.assertEqual(app.game.layout.width, 80)
        self.assertTrue(app.game.layout.compact)
        self.assertNotEqual(_visual_snapshot(app.game), before)

    def test_pause_freezes_every_scene_element_while_queueing_scan_work(self):
        app = InteractiveApp(120, 35)
        _start_loading(self, app)
        app.record_progress(_scan_event("system information", 80))
        for _ in range(300):
            app.tick(0.05, 120, 35)
            if app.game.projectile is not None and app.game.alive_count() < 54:
                break
        self.assertIsNotNone(app.game.projectile)
        # Make sure the snapshot exercises every kind of moving/damageable
        # element simultaneously, including bunker damage and effects.
        game = app.game
        game.alien_projectiles.append(
            AlienProjectile(x_px=float(game.bunkers[0].x_px + 15), y_px=float(game.layout.ground_y * 4 - 30))
        )
        game.explosions.append(Explosion(cx=game.bunkers[0].x_px + 10, cy=20, elapsed=0.05))
        bunker = game.bunkers[0]
        damaged = False
        for y in range(bunker.height):
            for x in range(bunker.width):
                if bunker.intact_at(bunker.x_px + x, bunker.y_px + y):
                    bunker.damage_at(
                        bunker.x_px + x,
                        bunker.y_px + y,
                        ((0, 0), (1, 0), (0, 1), (1, 1)),
                    )
                    damaged = True
                    break
            if damaged:
                break
        self.assertTrue(damaged)
        pending_before = game.pending_shots
        earned_before = game.scan_shots_earned
        app.menu = PauseMenu(prompt="Paused test", options=["Continue"], body=["Frozen game"])
        app.mode = "menu"
        before = _visual_snapshot(game)
        for _ in range(10):
            app.tick(1.0, 120, 35)
        after_pause = _visual_snapshot(game)
        self.assertEqual(after_pause, before)
        self.assertEqual(game.pending_shots, pending_before)
        self.assertIn("PAUSED", app.render().plain)

        # Diagnostics may finish while the paused menu is open; the earned
        # shots queue as state, but no game element advances until resume.
        _send_scan_progress(app)
        newly_earned = 55 - earned_before
        self.assertEqual(game.scan_shots_earned, 55)
        self.assertEqual(game.alive_count(), before["alive"])
        self.assertEqual(game.pending_shots, pending_before + newly_earned)
        self.assertEqual(_visual_snapshot(game), before)
        app.tick(5.0, 120, 35)
        self.assertEqual(_visual_snapshot(game), before)

        app.menu = None
        app.mode = "loading"
        app.tick(0.1, 120, 35)
        resumed = _visual_snapshot(game)
        self.assertNotEqual(resumed, before)

        app.diagnostic_finished(json.loads(json.dumps(FAKE_REPORT)))
        verification = verify_diagnostic_report(
            json.loads(json.dumps(FAKE_REPORT)), progress_callback=app.record_progress
        )
        app.verification_finished(verification)
        _run_until(self, app, lambda: app.menu is not None)
        self.assertEqual(app.game.phase, "victory")
        self.assertTrue(app.game.finalized)
        self.assertEqual(app.game.alive_count(), 0)
        self.assertEqual(app.game.bunkers, [])
        self.assertEqual(app.game.boss_hp, 0)
        self.assertIn("SCAN COMPLETE", app.render().plain)

    def test_pause_freezes_boss_movement_hp_and_projectiles_while_verifying(self):
        app = InteractiveApp(120, 35)
        _start_loading(self, app)
        _send_scan_progress(app)
        app.diagnostic_finished(json.loads(json.dumps(FAKE_REPORT)))
        _run_until(self, app, lambda: app.game.phase == "boss")
        game = app.game
        self.assertEqual(game.boss_hp, VERIFICATION_CHECK_COUNT)
        self.assertEqual(game.boss_pending_damage, 0)
        self.assertEqual(game.bunkers, [])
        app.menu = PauseMenu(prompt="Paused test", options=["Continue"], body=["Frozen boss"])
        app.mode = "menu"
        before = _visual_snapshot(game)
        for _ in range(5):
            app.tick(1.0, 120, 35)
        self.assertEqual(_visual_snapshot(game), before)
        self.assertEqual(game.boss_hp, VERIFICATION_CHECK_COUNT)

        # Verification success while paused only queues pending damage.
        for index in range(4):
            app.record_progress(
                ProgressEvent(
                    f"verification {index}",
                    phase="verify",
                    earned=1,
                    total=VERIFICATION_CHECK_COUNT,
                    ok=True,
                    check_id=f"paused-check-{index}",
                    detail="ok",
                )
            )
        self.assertEqual(game.boss_pending_damage, 4)
        self.assertEqual(game.boss_hp, VERIFICATION_CHECK_COUNT)
        self.assertEqual(_visual_snapshot(game), before)
        app.tick(5.0, 120, 35)
        self.assertEqual(_visual_snapshot(game), before)

        app.menu = None
        app.mode = "loading"
        for _ in range(500):
            app.tick(0.02, 120, 35)
            if game.boss_hp < VERIFICATION_CHECK_COUNT:
                break
        self.assertEqual(game.boss_hp, VERIFICATION_CHECK_COUNT - 1)
        self.assertEqual(game.boss_pending_damage, 3)
        self.assertNotEqual(_visual_snapshot(game), before)

    def test_verification_failure_stops_encounter_without_victory(self):
        app = InteractiveApp(120, 35)
        _start_loading(self, app)
        _send_scan_progress(app)
        report = json.loads(json.dumps(FAKE_REPORT))
        app.diagnostic_finished(report)
        bad_report = json.loads(json.dumps(FAKE_REPORT))
        bad_report["findings"] = []
        verification = verify_diagnostic_report(
            bad_report, progress_callback=app.record_progress
        )
        self.assertFalse(verification["ok"])
        self.assertTrue(app.game.verification_failed)
        app.verification_finished(verification)
        self.assertEqual(app.mode, "menu")
        self.assertEqual(app.exit_code, 1)
        self.assertEqual(app.menu.prompt, "Report verification failed")
        self.assertFalse(app.menu.allow_back)
        self.assertEqual(
            app.menu.options, ["[1] View Diagnostic Findings", "[2] Exit"]
        )
        failure_text = "\n".join(app.menu.body)
        self.assertIn("assessment", failure_text.lower())

        # No amount of tick time may advance the stopped scan or start victory.
        before = _visual_snapshot(app.game)
        for _ in range(500):
            app.tick(0.2, 120, 35)
        self.assertEqual(_visual_snapshot(app.game), before)
        self.assertEqual(app.game.phase, "scan")
        self.assertFalse(app.game.finalized)
        rendered = app.render().plain
        self.assertIn("PAUSED", rendered)
        self.assertIn("Report verification failed", rendered)
        self.assertNotIn("SCAN COMPLETE", rendered)
        self.assertNotIn("GAME OVER", rendered)

        # Findings remain viewable; leaving the failure flow exits cleanly and
        # never converts the failure into a victory.
        app.handle_key("enter")
        self.assertEqual(app.menu.prompt, "Diagnostic findings")
        app.handle_key("escape")
        self.assertIn(app.mode, ("menu", "exit", "finished"))
        self.assertNotEqual(app.game.phase, "victory")
        while app.mode not in ("exit", "finished"):
            app.handle_key("down")
            app.handle_key("enter")
        for _ in range(100):
            app.tick(0.1, 120, 35)
            if app.mode == "finished":
                break
        self.assertEqual(app.mode, "finished")
        self.assertEqual(app.exit_code, 1)
        self.assertFalse(app.game.finalized)

    def test_main_menu_findings_approval_cancel_result_and_revert_flow(self):
        calls = {"plan": 0, "repair": 0, "revert": 0}
        plan_report = {
            "status": "PLAN",
            "plan": {
                "candidates": [
                    {
                        "eligible": True,
                        "candidate": {
                            "id": "qdisc_mq_fq_pacing",
                            "risk": "MODERATE",
                            "description": "Enable validated fq pacing on the existing mq layout.",
                            "apply_operation": "tc qdisc delete/add on parent 1:1",
                            "rollback_operation": "restore captured original qdisc parameters",
                            "required_privileges": "root (runtime qdisc)",
                        },
                    },
                    {
                        "eligible": False,
                        "candidate": {"id": "tcp_congestion_bbr", "risk": "MODERATE"},
                        "reasons": ["baseline benchmark report required"],
                    },
                ]
            },
        }

        def plan_loader():
            calls["plan"] += 1
            return plan_report

        def repair_runner(candidate):
            calls["repair"] += 1
            self.assertEqual(candidate["id"], "qdisc_mq_fq_pacing")
            return {
                "status": "VALIDATED",
                "changed_configuration": True,
                "experiment": {
                    "rollback": {"success": True, "reason": "validated configuration"},
                    "manual_recovery": None,
                },
            }

        def revert_runner():
            calls["revert"] += 1
            return {"status": "ROLLED_BACK", "changed_configuration": True}

        app = InteractiveApp(
            96,
            32,
            plan_loader=plan_loader,
            repair_runner=repair_runner,
            revert_runner=revert_runner,
        )
        _finish_to_main_menu(self, app)
        main = app.menu
        self.assertEqual(main.prompt, "What would you like to do?")
        self.assertEqual(
            main.options,
            [
                "[1] Attempt Suggested Fix(es)",
                "[2] Revert All Changes",
                "[3] View Diagnostic Findings",
                "[4] Exit",
            ],
        )
        main_text = "\n".join(main.body)
        self.assertIn("Findings: 1", main_text)
        self.assertIn("Synthetic warning finding", main_text)
        self.assertIn("WARNING:", main_text)
        self.assertIn("No changes have been made yet.", main_text)

        # Number keys select a visible menu option directly. View findings
        # keeps the paused presentation and returns to the same main menu.
        app.handle_key("3")
        self.assertIsNot(app.menu, main)
        self.assertEqual(app.menu.prompt, "Diagnostic findings")
        self.assertIn("[WARNING] Synthetic warning finding", "\n".join(app.menu.body))
        self.assertIn("evidence: synthetic evidence line", "\n".join(app.menu.body))
        app.handle_key("escape")
        self.assertIs(app.menu, main)
        self.assertEqual(main.selected, 2)

        # Attempt Suggested Fix(es) first opens a read-only planning/approval
        # dialog, never a change.
        app.handle_key("1")
        self.assertEqual(app.mode, "plan_pending")
        self.assertEqual(calls, {"plan": 0, "repair": 0, "revert": 0})
        app.execute_pending_plan()
        self.assertEqual(calls, {"plan": 1, "repair": 0, "revert": 0})
        approval = app.menu
        self.assertEqual(approval.prompt, "Attempt this suggested fix?")
        self.assertEqual(
            approval.options, ["[1] Yes, attempt the fix", "[2] No, go back"]
        )
        self.assertEqual(approval.selected, 1)  # Safe default is to go back.
        approval_text = "\n".join(approval.body)
        self.assertIn("Enable validated fq pacing", approval_text)
        self.assertIn("tc qdisc delete/add on parent 1:1", approval_text)
        self.assertIn("restore captured original qdisc parameters", approval_text)
        self.assertIn("root (runtime qdisc)", approval_text)

        # The default Enter choice cancels and executes no repair.
        app.handle_key("enter")
        self.assertIs(app.menu, main)
        self.assertEqual(calls, {"plan": 1, "repair": 0, "revert": 0})

        # The explicit yes option executes the existing repair runner only then.
        app.handle_key("1")
        self.assertEqual(main.selected, 0)
        app.execute_pending_plan()
        approval = app.menu
        app.handle_key("1")
        self.assertEqual(app.mode, "repair_pending")
        self.assertEqual(calls["repair"], 0)
        app.execute_pending_repair()
        self.assertEqual(calls["repair"], 1)
        self.assertEqual(app.mode, "menu")
        self.assertEqual(app.menu.prompt, "Suggested fix result")
        result_text = "\n".join(app.menu.body)
        self.assertIn("Status: VALIDATED", result_text)
        self.assertIn("Changed configuration: yes", result_text)
        self.assertIn("Rollback:", result_text)
        self.assertEqual(app.menu.options, ["[1] Back to menu", "[2] Exit"])
        app.handle_key("1")
        self.assertIs(app.menu, main)
        self.assertEqual(main.selected, 0)

        # Revert All Changes runs only after its menu selection and returns a
        # plain-language result before going back to the same menu.
        app.handle_key("2")
        self.assertEqual(app.mode, "revert_pending")
        self.assertEqual(calls["revert"], 0)
        app.execute_pending_revert()
        self.assertEqual(calls["revert"], 1)
        self.assertEqual(app.mode, "menu")
        self.assertEqual(app.menu.prompt, "Changes reverted")
        self.assertIn("previous settings have been restored", "\n".join(app.menu.body))
        app.handle_key("1")
        self.assertIs(app.menu, main)

    def test_revert_runner_rolls_back_all_applied_repairs_newest_first(self):
        status = {
            "status": "STATUS",
            "experiments": [
                {"experiment_id": "exp-old", "status": "VALIDATED"},
                {"experiment_id": "exp-failed", "status": "ROLLBACK_FAILED"},
                {"experiment_id": "exp-new", "status": "KEPT"},
                {"experiment_id": "exp-older-rolled", "status": "ROLLED_BACK"},
            ],
        }
        calls = []

        def fake_cli(arguments, *, include_sensitive=False):
            calls.append(list(arguments))
            if arguments[:2] == ["repair", "status"]:
                return status
            experiment_id = arguments[arguments.index("--experiment") + 1]
            return {
                "status": "ROLLED_BACK",
                "changed_configuration": True,
                "experiment": {"experiment_id": experiment_id},
            }

        with mock.patch.object(
            terminal_ui, "_local_cli_json", side_effect=fake_cli
        ):
            result = terminal_ui.default_revert_runner()
        self.assertEqual(result["status"], "ROLLED_BACK")
        self.assertTrue(result["changed_configuration"])
        rollback_ids = [
            call[call.index("--experiment") + 1]
            for call in calls
            if call[:2] == ["repair", "rollback"]
        ]
        self.assertEqual(rollback_ids, ["exp-new", "exp-old"])

    def test_revert_runner_reports_no_changes_and_partial_failure(self):
        with mock.patch.object(
            terminal_ui,
            "_local_cli_json",
            return_value={"status": "STATUS", "experiments": []},
        ):
            empty = terminal_ui.default_revert_runner()
        self.assertEqual(empty["status"], "NO_CHANGES")

        def failing_cli(arguments, *, include_sensitive=False):
            if arguments[:2] == ["repair", "status"]:
                return {
                    "status": "STATUS",
                    "experiments": [{"experiment_id": "exp-1", "status": "VALIDATED"}],
                }
            return {
                "status": "ROLLBACK_BLOCKED_DRIFT",
                "error": "live setting changed outside the tool",
                "changed_configuration": False,
                "experiment": {
                    "manual_recovery": "Inspect the saved snapshot before retrying."
                },
            }

        with mock.patch.object(
            terminal_ui, "_local_cli_json", side_effect=failing_cli
        ):
            failed = terminal_ui.default_revert_runner()
        self.assertEqual(failed["status"], "ROLLBACK_BLOCKED_DRIFT")
        self.assertIn("outside the tool", failed["error"])

        app = InteractiveApp(96, 32, revert_runner=lambda: failed)
        _finish_to_main_menu(self, app)
        app.handle_key("2")
        self.assertEqual(app.mode, "revert_pending")
        app.execute_pending_revert()
        self.assertEqual(app.menu.prompt, "Could not revert all changes")
        self.assertIn("Status: ROLLBACK_BLOCKED_DRIFT", "\n".join(app.menu.body))
        self.assertIn("No further changes will be made automatically.", "\n".join(app.menu.body))

    def test_revert_runner_recovers_interrupted_repair_before_rollback(self):
        calls = []
        statuses = iter([
            {
                "status": "STATUS",
                "pending_recovery": [
                    {
                        "experiment_id": "exp-interrupted",
                        "candidate_id": "qdisc_mq_fq_pacing",
                        "status": "APPLYING",
                        "action": "recover",
                    }
                ],
                "experiments": [
                    {"experiment_id": "exp-interrupted", "status": "APPLYING"}
                ],
            },
            {
                "status": "STATUS",
                "pending_recovery": [],
                "experiments": [
                    {"experiment_id": "exp-interrupted", "status": "ROLLED_BACK"}
                ],
            },
        ])

        def fake_cli(arguments, *, include_sensitive=False):
            calls.append(list(arguments))
            if arguments[:2] == ["repair", "status"]:
                return next(statuses)
            if arguments[:2] == ["repair", "recover"]:
                return {"status": "RECOVERED", "changed_configuration": True}
            raise AssertionError(arguments)

        with mock.patch.object(
            terminal_ui, "_local_cli_json", side_effect=fake_cli
        ):
            result = terminal_ui.default_revert_runner()
        self.assertEqual(result["status"], "ROLLED_BACK")
        self.assertTrue(result["changed_configuration"])
        self.assertEqual(
            [call[:2] for call in calls],
            [["repair", "status"], ["repair", "recover"], ["repair", "status"]],
        )

    def test_revert_runner_reports_unresolved_interrupted_repair(self):
        def fake_cli(arguments, *, include_sensitive=False):
            if arguments[:2] == ["repair", "status"]:
                return {
                    "status": "STATUS",
                    "pending_recovery": [
                        {
                            "experiment_id": "exp-blocked",
                            "status": "ROLLBACK_BLOCKED_DRIFT",
                            "action": "manual_required",
                            "reason": "unrelated live change detected",
                        }
                    ],
                    "experiments": [],
                }
            if arguments[:2] == ["repair", "recover"]:
                return {"status": "RECOVERED", "changed_configuration": False}
            raise AssertionError(arguments)

        with mock.patch.object(
            terminal_ui, "_local_cli_json", side_effect=fake_cli
        ):
            result = terminal_ui.default_revert_runner()
        self.assertEqual(result["status"], "RECOVERY_REQUIRED")
        self.assertIn("unrelated live change detected", result["error"])
        self.assertEqual(
            result["pending_recovery"][0]["experiment_id"], "exp-blocked"
        )

        app = InteractiveApp(96, 32, revert_runner=lambda: result)
        _finish_to_main_menu(self, app)
        app.handle_key("2")
        app.execute_pending_revert()
        text = "\n".join(app.menu.body)
        self.assertEqual(app.menu.prompt, "Could not revert all changes")
        self.assertIn("Needs attention:", text)
        self.assertIn("unrelated live change detected", text)

    def test_exit_destruction_only_on_explicit_exit_and_interrupt_is_clean(self):
        app = InteractiveApp(96, 32)
        _finish_to_main_menu(self, app)
        main = app.menu
        self.assertFalse(app.game.exit_active)
        app.handle_key("down")
        app.handle_key("down")
        app.handle_key("down")
        self.assertEqual(main.selected, 3)
        app.handle_key("enter")
        self.assertEqual(app.mode, "exit")
        self.assertTrue(app.game.exit_active)
        self.assertNotIn("GAME OVER", app.render().plain)
        seen_frames = set()
        for _ in range(30):
            app.tick(0.1, 96, 32)
            seen_frames.add(app.render().plain)
            if app.mode == "game_over":
                break
        self.assertEqual(app.mode, "game_over")
        self.assertGreaterEqual(len(seen_frames), 3)
        game_over = app.render()
        self.assertIn("GAME OVER", game_over.plain)
        self.assertIn("SCORE", game_over.plain)
        for _ in range(30):
            app.tick(0.1, 96, 32)
            if app.mode == "finished":
                break
        self.assertEqual(app.mode, "finished")
        self.assertEqual(app.exit_code, 0)

        # Interruption cleanup path never starts the explicit exit destruction.
        interrupted = InteractiveApp(96, 32)
        interrupted.record_progress("system information")
        interrupted.interrupt(130)
        self.assertEqual(interrupted.mode, "finished")
        self.assertEqual(interrupted.exit_code, 130)
        self.assertFalse(interrupted.game.exit_active)
        self.assertFalse(interrupted.game.exit_finished)
        self.assertNotIn("GAME OVER", interrupted.render().plain)

    def test_diagnostic_failure_is_visible_in_paused_screen(self):
        app = InteractiveApp(96, 32)
        _start_loading(self, app)
        app.diagnostic_failed("collector failed: synthetic reason")
        self.assertEqual(app.mode, "error")
        self.assertEqual(app.exit_code, 1)
        frame = app.render()
        self.assertIn("PAUSED", frame.plain)
        self.assertIn("Diagnostic failed", frame.plain)
        self.assertIn("collector failed: synthetic reason", frame.plain)
        self.assertIn("Exit", frame.plain)


class TerminalBackendTests(unittest.TestCase):
    def test_terminal_capability_detection_and_no_color_restore(self):
        class TTY(io.StringIO):
            def isatty(self):
                return True
        self.assertFalse(is_interactive_terminal(io.StringIO(), io.StringIO(), {"TERM": "xterm"}))
        self.assertFalse(is_interactive_terminal(TTY(), TTY(), {"TERM": "dumb"}))
        self.assertFalse(is_interactive_terminal(TTY(), TTY(), {"TERM": ""}))
        with mock.patch.object(terminal_ui, "curses", object()):
            self.assertTrue(is_interactive_terminal(TTY(), TTY(), {"TERM": "xterm-256color"}))

        fake_curses = mock.MagicMock()
        fake_curses.error = OSError
        screen = mock.MagicMock()
        screen.getmaxyx.return_value = (24, 80)
        fake_curses.initscr.return_value = screen
        fake_curses.has_colors.return_value = True
        fake_curses.color_pair.side_effect = lambda pair: 10 * pair
        with mock.patch.object(terminal_ui, "curses", fake_curses), \
                mock.patch.dict(os.environ, {"NO_COLOR": "1"}, clear=False):
            terminal = CursesTerminal()
            terminal.open()
            self.assertFalse(terminal.color_enabled)
            self.assertEqual(fake_curses.start_color.call_count, 0)
            terminal.draw(Frame(["hello"], [[STYLE_WHITE] * 5]))
            self.assertTrue(screen.addstr.called)
            self.assertEqual(screen.addstr.call_args.args[3], 0)
            terminal.close()
        self.assertGreaterEqual(fake_curses.endwin.call_count, 1)
        self.assertTrue(any(call.args and call.args[0] is False for call in screen.keypad.call_args_list))

    def test_backend_resize_and_interrupt_close_without_exit_animation(self):
        drawn_frames = []
        sizes = [(96, 32), (80, 24)]
        state = {"keys": 0, "closed": False}

        class FakeTerminal:
            def open(self):
                pass

            def size(self):
                index = min(state["keys"], len(sizes) - 1)
                return sizes[index]

            def draw(self, frame):
                drawn_frames.append(frame)

            def key(self):
                state["keys"] += 1
                if state["keys"] == 1:
                    return -1
                raise KeyboardInterrupt

            def close(self):
                state["closed"] = True

        collect_calls = {"count": 0}

        def fake_collect(root, redactor, include_sensitive, progress_callback=None, **kwargs):
            collect_calls["count"] += 1
            if progress_callback is not None:
                progress_callback("system information")
            return json.loads(json.dumps(FAKE_REPORT))

        with mock.patch.object(terminal_ui, "CursesTerminal", FakeTerminal), \
                mock.patch.object(terminal_ui, "collect_diagnostic_report", side_effect=fake_collect):
            code = terminal_ui._run_curses_ui(DoctorRoot(), Redactor(DoctorRoot()), False)
        self.assertEqual(code, 130)
        self.assertTrue(state["closed"])
        self.assertEqual(collect_calls["count"], 0)
        self.assertGreaterEqual(len(drawn_frames), 2)
        self.assertEqual(len(drawn_frames[0].lines), 32)
        self.assertEqual(len(drawn_frames[1].lines), 24)
        self.assertIn("RTL8126 DOCTOR", drawn_frames[0].plain)
        self.assertFalse(any("GAME OVER" in frame.plain for frame in drawn_frames))

    @unittest.skipIf(terminal_ui.curses is None, "curses is unavailable")
    def test_backend_worker_runs_scan_then_report_verification_end_to_end(self):
        drawn_frames = []
        state = {"opening_key_sent": False, "menu_key_stage": 0, "closed": False}

        class FakeTerminal:
            def __init__(self):
                self.last_frame = None

            def open(self):
                pass

            def size(self):
                return (120, 35)

            def draw(self, frame):
                self.last_frame = frame
                drawn_frames.append(frame)

            def key(self):
                if not state["opening_key_sent"]:
                    state["opening_key_sent"] = True
                    return 10  # Enter on PLAY, before any diagnostics start.
                text = self.last_frame.plain if self.last_frame is not None else ""
                if "What would you like to do?" in text:
                    state["menu_key_stage"] += 1
                    if state["menu_key_stage"] == 1:
                        return ord("4")  # Number-key shortcut for Exit.
                return -1

            def close(self):
                state["closed"] = True

        clock = {"now": 0.0}

        def fake_monotonic():
            clock["now"] += 0.2
            return clock["now"]

        collect_calls = []
        verify_calls = []

        def fake_collect(
            root,
            redactor,
            include_sensitive,
            progress_callback=None,
            run_verification=True,
        ):
            collect_calls.append(run_verification)
            for label, weight in SCAN_STAGE_EVENTS:
                progress_callback(
                    ProgressEvent(
                        label,
                        phase="scan",
                        earned=weight,
                        total=SCAN_WORK_TOTAL,
                    )
                )
            return json.loads(json.dumps(FAKE_REPORT))

        real_verify = verify_diagnostic_report

        def fake_verify(report, progress_callback=None):
            verify_calls.append(json.loads(json.dumps(report)))
            return real_verify(report, progress_callback=progress_callback)

        with mock.patch.object(terminal_ui, "CursesTerminal", FakeTerminal), \
                mock.patch.object(terminal_ui, "collect_diagnostic_report", side_effect=fake_collect), \
                mock.patch.object(terminal_ui, "verify_diagnostic_report", side_effect=fake_verify), \
                mock.patch.object(terminal_ui.time, "monotonic", side_effect=fake_monotonic):
            code = terminal_ui._run_curses_ui(
                DoctorRoot(), Redactor(DoctorRoot()), False
            )
        self.assertEqual(code, 0)
        self.assertTrue(state["closed"])
        self.assertEqual(collect_calls, [False])
        self.assertEqual(len(verify_calls), 1)
        self.assertEqual(verify_calls[0]["schema_version"], "1.0")
        self.assertEqual(state["menu_key_stage"], 1)

        plain_frames = [frame.plain for frame in drawn_frames]
        self.assertTrue(any("RTL8126 DOCTOR" in text for text in plain_frames))
        self.assertTrue(any("SCORE 00000" in text for text in plain_frames))
        self.assertTrue(any("BOSS HP [" in text for text in plain_frames))
        self.assertTrue(any("SCAN COMPLETE" in text for text in plain_frames))
        self.assertTrue(any("What would you like to do?" in text for text in plain_frames))
        self.assertTrue(any("PAUSED" in text for text in plain_frames))
        self.assertTrue(any("GAME OVER" in text for text in plain_frames))

    def test_curses_terminal_colors_when_enabled(self):
        fake_curses = mock.MagicMock()
        fake_curses.error = OSError
        screen = mock.MagicMock()
        screen.getmaxyx.return_value = (24, 80)
        fake_curses.initscr.return_value = screen
        fake_curses.has_colors.return_value = True
        fake_curses.color_pair.side_effect = lambda pair: 10 * pair
        with mock.patch.object(terminal_ui, "curses", fake_curses), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NO_COLOR", None)
            terminal = CursesTerminal()
            terminal.open()
            self.assertTrue(terminal.color_enabled)
            self.assertGreaterEqual(fake_curses.start_color.call_count, 1)
            self.assertEqual(fake_curses.init_pair.call_count, 4)
            pair_ids = [call.args[0] for call in fake_curses.init_pair.call_args_list]
            self.assertEqual(pair_ids, [1, 2, 3, 4])
            terminal.draw(Frame(["hi"], [[STYLE_GREEN, STYLE_WHITE]]))
            self.assertTrue(screen.bkgd.called)
            terminal.close()


class TerminalCLITests(unittest.TestCase):
    def setUp(self):
        self.fx = DoctorFixture()
        self.fx.add_adapter("0000:01:00.0", iface="enp1s0", driver="r8126")

    def tearDown(self):
        self.fx.cleanup()

    def test_non_tty_interactive_fallback_and_existing_cli_json_unchanged(self):
        proc = self.fx.run("interactive")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("RTL8126 Doctor", proc.stdout)
        self.assertIn("Result:", proc.stdout)
        self.assertIn("NOTES", proc.stdout)
        self.assertNotIn("\x1b[", proc.stdout)
        self.assertNotIn("SCORE 00000", proc.stdout)

        diag_json = self.fx.run("diagnose", "--json")
        self.assertEqual(diag_json.returncode, 0, diag_json.stderr)
        report = json.loads(diag_json.stdout)
        self.assertEqual(report["schema_version"], "1.0")
        self.assertEqual(report["tool"]["name"], "rtl8126-doctor")
        self.assertIn("findings", report)
        self.assertIn("assessment", report)
        help_proc = self.fx.run("--help")
        self.assertEqual(help_proc.returncode, 0)
        self.assertIn("diagnose", help_proc.stdout)
        self.assertIn("interactive", help_proc.stdout)
        self.assertIn("benchmark", help_proc.stdout)
        self.assertIn("repair", help_proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
