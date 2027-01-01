"""Interactive Space Invaders terminal presentation for RTL8126 Doctor.

This module is a presentation layer only.  Diagnostics run through the
existing read-only collection pipeline in a background thread; repair plan and
experiment actions invoke the existing repair CLI as subprocesses so no repair
logic is duplicated here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import locale
import math
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import textwrap
import threading
import time

try:  # curses is standard library; availability is expected on Linux.
    import curses
except Exception:  # pragma: no cover - only used on unusual platforms
    curses = None  # type: ignore[assignment]

from .collect import (
    SCAN_WORK_TOTAL,
    VERIFICATION_CHECK_COUNT,
    collect_diagnostic_report,
    verify_diagnostic_report,
)
from .detect import DoctorRoot
from .privacy import Redactor
from .report import render_human

STYLE_BG = "bg"
STYLE_WHITE = "white"
STYLE_GREEN = "green"
STYLE_RED = "red"
STYLE_RED_BG = "red_bg"

PIXEL_FILLED = "#"
PIXEL_FILLED_UNICODE = "█"
GROUND_ASCII = "-"
GROUND_UNICODE = "━"
FULL_MIN_WIDTH = 90
FULL_MIN_HEIGHT = 32
COMPACT_MIN_WIDTH = 78
COMPACT_MIN_HEIGHT = 24

# Exact 1978 Space Invaders alien shapes, extracted from the original arcade
# bitmap data.  Squid: 8x8 px, Crab: 11x8 px, Octopus: 12x8 px.  Each type has
# its two classic alternating walking frames.  '#' is a lit pixel and '.' is
# empty; the Braille layer packs these pixels into 2x4 terminal cells.
SQUID_FRAMES = (
    (
        "...##...",
        "..####..",
        ".######.",
        "##.##.##",
        "########",
        "..#..#..",
        ".#.##.#.",
        "#.#..#.#",
    ),
    (
        "...##...",
        "..####..",
        ".######.",
        "##.##.##",
        "########",
        ".#.##.#.",
        "#......#",
        ".#....#.",
    ),
)
CRAB_FRAMES = (
    (
        "..#.....#..",
        "#..#...#..#",
        "#.#######.#",
        "###.###.###",
        "###########",
        ".#########.",
        "..#.....#..",
        ".#.......#.",
    ),
    (
        "..#.....#..",
        "...#...#...",
        "..#######..",
        ".##.###.##.",
        "###########",
        "#.#######.#",
        "#.#.....#.#",
        "...##.##...",
    ),
)
OCTOPUS_FRAMES = (
    (
        "....####....",
        ".##########.",
        "############",
        "###..##..###",
        "############",
        "...##..##...",
        "..##.##.##..",
        "##........##",
    ),
    (
        "....####....",
        ".##########.",
        "############",
        "###..##..###",
        "############",
        "..###..###..",
        ".##..##..##.",
        "..##....##..",
    ),
)
ALIEN_SPRITE_FRAMES = (SQUID_FRAMES, CRAB_FRAMES, OCTOPUS_FRAMES)

# Original-style Laser Base cannon: 16x8 canvas, 13 illuminated pixels across
# the solid base, narrow raised barrel, sloped shoulders, compact proportions.
PLAYER_CANNON_BITMAP = (
    ".......#........",
    "......###.......",
    "......###.......",
    ".....#####......",
    "...#########....",
    "..###########...",
    ".#############..",
    ".#############..",
)
# Original-style bunkers rendered as compact pixel silhouettes.
BUNKER_FULL_BITMAP = (
    "......########......",
    "....############....",
    "...##############...",
    "..################..",
    ".##################.",
    "####################",
    "####################",
    "####################",
    "#####..........#####",
    "####............####",
    "###..............###",
    "###..............###",
)
BUNKER_COMPACT_BITMAP = (
    "...##########...",
    ".##############.",
    "################",
    "################",
    "################",
    "####........####",
    "###..........###",
    "###..........###",
)
# Small pixel burst used when an alien is hit (8x8).
ALIEN_EXPLOSION_FRAMES = (
    (
        "...#....",
        "..#.#...",
        ".#...#..",
        "#..#..#.",
        ".#...#..",
        "..#.#...",
        "...#....",
        "........",
    ),
    (
        "#..#..#.",
        ".#.#.#..",
        "..#.#...",
        "###.###.",
        "..#.#...",
        ".#.#.#..",
        "#..#..#.",
        "........",
    ),
    (
        "#.......",
        "..#.....",
        "....#...",
        "........",
        "...#....",
        ".....#..",
        ".......#",
        "........",
    ),
)
# Player cannon destruction frames for the explicit Exit sequence, drawn in the
# same compact 16x8 pixel-art language as the Laser Base itself.
PLAYER_DESTRUCTION_FRAMES = (
    (
        ".......##.......",
        ".....#.##.#.....",
        "..#..#....#..#..",
        "....#..##..#....",
        ".#....#..#....#.",
        "....#..##..#....",
        "..#..#....#..#..",
        ".......##.......",
    ),
    (
        "..#...#..#...#..",
        "#...#......#...#",
        "..#....##....#..",
        "....#..##..#....",
        "#..#........#..#",
        "..#....##....#..",
        "#...#......#...#",
        "..#...#..#...#..",
    ),
    (
        "#...#....#...#..",
        "..#....#....#...",
        "#..#........#..#",
        "....#......#....",
        "..#..........#..",
        "#...#......#...#",
        "..#....#..#.....",
        "#..............#",
    ),
    (
        "#..............#",
        "................",
        "....#......#....",
        "................",
        "..#..........#..",
        "................",
        "........#.......",
        "................",
    ),
)
# Original single-pixel-wide player shot, 1x4 pixels.
PLAYER_SHOT_BITMAP = ("#", "#", "#", "#")
# Large final verification boss: 32x16 pixel Space Invaders-style alien.
BOSS_BITMAP = (
    "....##....................##....",
    "...####..................####...",
    "..######................######..",
    ".########..............########.",
    ".#########............#########.",
    "###########..........###########",
    "############........############",
    "##############....##############",
    "###############..###############",
    "##########..########..##########",
    "################################",
    "##############....##############",
    "##############....##############",
    "#############......#############",
    "..####..####........####..####..",
    ".##..#..#..#........#..#..#..##.",
)
# Small zig-zag alien projectile, 2x4 pixels.
ALIEN_SHOT_BITMAP = ("#.", ".#", "#.", ".#")
# Pixel damage patterns used when projectiles strike an intact bunker pixel.
PLAYER_BUNKER_DAMAGE = tuple(
    (dx, dy) for dy in range(-3, 4) for dx in range(-2, 3)
)
ALIEN_BUNKER_DAMAGE = PLAYER_BUNKER_DAMAGE

PIXEL_FONT = {
    "G": (".###.", "#...#", "#.###", "#...#", ".###."),
    "A": (".###.", "#...#", "#####", "#...#", "#...#"),
    "M": ("#...#", "##.##", "#.#.#", "#...#", "#...#"),
    "E": ("#####", "#....", "####.", "#....", "#####"),
    "O": (".###.", "#...#", "#...#", "#...#", ".###."),
    "V": ("#...#", "#...#", "#...#", ".#.#.", "..#.."),
    "R": ("####.", "#...#", "####.", "#.#..", "#..#."),
}

# Formation layout: diagnostic work is split across this 5 x 11 grid.
FORMATION_ROWS = 5
FORMATION_COLUMNS = 11
TOTAL_ALIENS = FORMATION_ROWS * FORMATION_COLUMNS

# Gameplay pacing. Durations are in seconds. Speeds are in terminal cells per
# second unless the name ends in _PX (terminal pixels per second).
PLAYER_LIVES = 3
STARTING_HIGH_SCORE = 3000
CANNON_CENTER_OFFSET_PX = 7
MARCH_INTERVAL = 0.55
SHOT_SPEED = 250.0
AIM_SPEED = 600.0
ALIEN_SHOT_INTERVAL = 1.6
ALIEN_SHOT_FIRST_DELAY = 0.8
ALIEN_SHOT_SPEED_PX = 52.0
BOOT_DURATION = 1.0
SHOT_FIRE_INTERVAL = 0.12
BOSS_ENTER_DURATION = 0.75
BOSS_VICTORY_DURATION = 1.7
BOSS_DAMAGE_REACTION = 0.18
BOSS_SWAY_SPEED = 1.15
BOSS_SWAY_FULL_PX = 8.0
BOSS_SWAY_COMPACT_PX = 6.0
BOSS_TOP_CELLS_FULL = 5
BOSS_TOP_CELLS_COMPACT = 4
BOSS_ENTRY_OFFSET_PX = 28
BOSS_SHOT_SPEED_PX = SHOT_SPEED * 4.0
VICTORY_BOSS_VISIBLE_SECONDS = 0.35
VICTORY_BURST_STAGGER_SECONDS = 0.12
VICTORY_BURST_FRAMES_PER_SECOND = 10.0
EXPLOSION_DURATION = 0.24
EXIT_FRAME_DURATION = 0.18
EXIT_FRAMES = 5
GAME_OVER_HOLD = 1.2


@dataclass
class Frame:
    lines: list[str]
    styles: list[list[str]]

    @property
    def plain(self) -> str:
        return "\n".join(self.lines)


class Canvas:
    def __init__(self, width: int, height: int):
        self.width = max(1, int(width))
        self.height = max(1, int(height))
        self.cells = [
            [(" ", STYLE_BG) for _ in range(self.width)]
            for _ in range(self.height)
        ]

    def put(self, x: int, y: int, text: str, style: str = STYLE_WHITE) -> None:
        if not isinstance(text, str):
            text = str(text)
        for index, char in enumerate(text):
            px = x + index
            if 0 <= px < self.width and 0 <= y < self.height:
                self.cells[y][px] = (char, style)

    def put_centered(self, y: int, text: str, style: str = STYLE_WHITE) -> None:
        x = max(0, (self.width - len(text)) // 2)
        self.put(x, y, text, style)

    def put_overlay(self, x: int, y: int, lines, style: str = STYLE_WHITE) -> None:
        for dy, line in enumerate(lines):
            for dx, char in enumerate(line):
                if char != " ":
                    self.put(x + dx, y + dy, char, style)

    def put_sprite(self, x: int, y: int, sprite, pixel: str, style: str) -> None:
        for dy, line in enumerate(sprite):
            for dx, char in enumerate(line):
                if char == "#":
                    self.put(x + dx, y + dy, pixel, style)

    def frame(self) -> Frame:
        lines = ["".join(cell[0] for cell in row) for row in self.cells]
        styles = [[cell[1] for cell in row] for row in self.cells]
        return Frame(lines, styles)


_BRAILLE_LEFT_BITS = (0x01, 0x02, 0x04, 0x40)
_BRAILLE_RIGHT_BITS = (0x08, 0x10, 0x20, 0x80)


class PixelLayer:
    """2x4 pixel bitmap layer converted to Unicode Braille or ASCII cells."""

    def __init__(self, cell_width: int, cell_height: int):
        self.cell_width = max(1, int(cell_width))
        self.cell_height = max(1, int(cell_height))
        self.pixel_width = self.cell_width * 2
        self.pixel_height = self.cell_height * 4
        self.bits = [bytearray(self.pixel_width) for _ in range(self.pixel_height)]

    def put_bitmap(self, x_px: int, y_px: int, rows) -> None:
        for dy, row in enumerate(rows):
            py = y_px + dy
            if not (0 <= py < self.pixel_height):
                continue
            target = self.bits[py]
            for dx, char in enumerate(row):
                if char != "#":
                    continue
                px = x_px + dx
                if 0 <= px < self.pixel_width:
                    target[px] = 1

    def draw_to_canvas(self, canvas: Canvas, style: str, unicode: bool) -> None:
        for cell_y in range(self.cell_height):
            y0 = cell_y * 4
            if y0 >= self.pixel_height:
                break
            for cell_x in range(self.cell_width):
                x0 = cell_x * 2
                mask = 0
                for dy in range(4):
                    row = self.bits[y0 + dy]
                    if row[x0]:
                        mask |= _BRAILLE_LEFT_BITS[dy]
                    if row[x0 + 1]:
                        mask |= _BRAILLE_RIGHT_BITS[dy]
                if not mask:
                    continue
                if unicode:
                    canvas.put(cell_x, cell_y, chr(0x2800 + mask), style)
                else:
                    canvas.put(cell_x, cell_y, "#", style)


@dataclass(frozen=True)
class ArcadeLayout:
    width: int
    height: int
    compact: bool
    cols: int
    rows: int
    sprite_w: int
    sprite_h: int
    gap_x: int
    gap_y: int
    alien_sprites: tuple
    formation_width: int
    formation_height: int
    initial_x: int
    initial_y: int
    max_y: int
    bunker_sprite: tuple
    bunker_w: int
    bunker_h: int
    bunkers: tuple
    cannon_sprite: tuple
    cannon_w: int
    cannon_h: int
    cannon_y: int
    cannon_min_center: int
    cannon_max_center: int
    ground_y: int


def build_layout(width: int, height: int) -> ArcadeLayout | None:
    if width >= FULL_MIN_WIDTH and height >= FULL_MIN_HEIGHT:
        compact = False
        gap_x, gap_y = 2, 2
        bunker_sprite = BUNKER_FULL_BITMAP
        bunker_w, bunker_h = 10, 3
        cannon_sprite = PLAYER_CANNON_BITMAP
        cannon_w, cannon_h = 7, 2
    elif width >= COMPACT_MIN_WIDTH and height >= COMPACT_MIN_HEIGHT:
        compact = True
        gap_x, gap_y = 1, 1
        bunker_sprite = BUNKER_COMPACT_BITMAP
        bunker_w, bunker_h = 8, 2
        cannon_sprite = PLAYER_CANNON_BITMAP
        cannon_w, cannon_h = 7, 2
    else:
        return None
    cols, rows = FORMATION_COLUMNS, FORMATION_ROWS
    sprite_w, sprite_h = 6, 2  # 12x8 px maximum sprite box in Braille cells
    formation_width = cols * sprite_w + (cols - 1) * gap_x
    formation_height = rows * sprite_h + (rows - 1) * gap_y
    initial_x = max(0, (width - formation_width) // 2)
    initial_y = 1
    ground_y = height - 1
    cannon_y = height - 3
    bunker_y = cannon_y - 1 - bunker_h
    max_y = max(initial_y, bunker_y - formation_height - 1)
    bunkers = []
    for index in range(4):
        center = int((index + 1) * width / 5)
        bx = max(0, min(width - bunker_w, center - bunker_w // 2))
        bunkers.append((bx, bunker_y))
    cannon_min = cannon_w // 2 + 1
    cannon_max = max(cannon_min, width - cannon_w // 2 - 2)
    return ArcadeLayout(
        width=width,
        height=height,
        compact=compact,
        cols=cols,
        rows=rows,
        sprite_w=sprite_w,
        sprite_h=sprite_h,
        gap_x=gap_x,
        gap_y=gap_y,
        alien_sprites=ALIEN_SPRITE_FRAMES,
        formation_width=formation_width,
        formation_height=formation_height,
        initial_x=initial_x,
        initial_y=initial_y,
        max_y=max_y,
        bunker_sprite=bunker_sprite,
        bunker_w=bunker_w,
        bunker_h=bunker_h,
        bunkers=tuple(bunkers),
        cannon_sprite=cannon_sprite,
        cannon_w=cannon_w,
        cannon_h=cannon_h,
        cannon_y=cannon_y,
        cannon_min_center=cannon_min,
        cannon_max_center=cannon_max,
        ground_y=ground_y,
    )


@dataclass
class Explosion:
    cx: int
    cy: int
    elapsed: float = 0.0
    duration: float = EXPLOSION_DURATION

    @property
    def frame_index(self) -> int:
        ratio = min(0.999, max(0.0, self.elapsed / max(0.01, self.duration)))
        return min(len(ALIEN_EXPLOSION_FRAMES) - 1, int(ratio * len(ALIEN_EXPLOSION_FRAMES)))


@dataclass
class Projectile:
    x: float
    y: float
    target_row: int
    target_col: int
    target_top: int


@dataclass
class AlienProjectile:
    x_px: float
    y_px: float


@dataclass
class BossProjectile:
    x_px: float
    y_px: float


@dataclass
class BunkerState:
    x_px: int
    y_px: int
    width: int
    height: int
    pixels: list[list[bool]]

    @classmethod
    def from_bitmap(cls, x_px: int, y_px: int, bitmap) -> "BunkerState":
        pixels = [[ch == "#" for ch in row] for row in bitmap]
        return cls(
            x_px=x_px,
            y_px=y_px,
            width=len(bitmap[0]),
            height=len(bitmap),
            pixels=pixels,
        )

    def intact_at(self, x_px: int, y_px: int) -> bool:
        local_x = x_px - self.x_px
        local_y = y_px - self.y_px
        if not (0 <= local_x < self.width and 0 <= local_y < self.height):
            return False
        return self.pixels[local_y][local_x]

    def damage_at(self, x_px: int, y_px: int, offsets) -> int:
        removed = 0
        for dx, dy in offsets:
            local_x = x_px - self.x_px + dx
            local_y = y_px - self.y_px + dy
            if 0 <= local_x < self.width and 0 <= local_y < self.height:
                if self.pixels[local_y][local_x]:
                    self.pixels[local_y][local_x] = False
                    removed += 1
        return removed

    def intact_pixels(self) -> int:
        return sum(1 for row in self.pixels for value in row if value)


class SpaceInvadersGame:
    """Pure, renderer-independent state for the Space Invaders loading scene."""

    def __init__(self, width: int = 90, height: int = 32):
        self.width = width
        self.height = height
        self.rows = FORMATION_ROWS
        self.cols = FORMATION_COLUMNS
        self.total_aliens = TOTAL_ALIENS
        self.alive = [[True] * self.cols for _ in range(self.rows)]
        self.score = 0
        self.hiscore = STARTING_HIGH_SCORE
        self.progress_events: list[str] = []
        self.scan_work_total = SCAN_WORK_TOTAL
        self.scan_work_completed = 0
        self.scan_shots_earned = 0
        self.pending_shots = 0
        self.fire_cooldown = 0.0
        self.phase = "scan"  # scan -> boss_enter -> boss -> victory
        self.diagnostic_done = False
        self.finalized = False
        self.explosions: list[Explosion] = []
        self.projectile: Projectile | None = None
        self.active_target: dict | None = None
        self.alien_projectiles: list[AlienProjectile] = []
        self.alien_shot_timer = ALIEN_SHOT_INTERVAL - ALIEN_SHOT_FIRST_DELAY
        self.alien_shot_count = 0
        self.bunkers: list[BunkerState] = []
        self.bunkers_removed = False
        self.direction = 1
        self.animation_frame = 0
        self.march_timer = 0.0
        self.exit_active = False
        self.exit_elapsed = 0.0
        self.exit_finished = False
        self.layout: ArcadeLayout | None = None
        self.formation_x = 0
        self.formation_y = 1
        self.cannon_x = float(width // 2)
        # Final verification boss state.
        self.boss_max_hp = VERIFICATION_CHECK_COUNT
        self.boss_hp = VERIFICATION_CHECK_COUNT
        self.boss_enter_elapsed = 0.0
        self.boss_sway_phase = 0.0
        self.boss_damage_reaction = 0.0
        self.boss_projectile: BossProjectile | None = None
        self.boss_pending_damage = 0
        self.boss_hit_count = 0
        self.verification_total = VERIFICATION_CHECK_COUNT
        self.verification_failed = False
        self.verification_failure_details: list[str] = []
        self.verification_done = False
        self.verification_ok: bool | None = None
        self.verification_seen: set[str] = set()
        self.victory_elapsed = 0.0
        self._ever_had_layout = False
        self.configure(width, height)

    # ------------------------------------------------------------------
    # Layout and state
    # ------------------------------------------------------------------
    def configure(self, width: int, height: int) -> None:
        if width == self.width and height == self.height and self.layout is not None:
            return
        old_layout = self.layout
        new_layout = build_layout(width, height)
        self.width, self.height = width, height

        # A resize can cancel an in-flight shot or boss projectile.  Convert
        # those actions back into queued earned work so resizing never loses
        # genuine diagnostic or verification progress.
        if (
            self.phase == "scan"
            and not self.exit_active
            and (self.active_target is not None or self.projectile is not None)
        ):
            self.pending_shots += 1
            self.active_target = None
            self.projectile = None
        if self.boss_projectile is not None:
            self.boss_pending_damage += 1
            self.boss_projectile = None
        self.alien_projectiles.clear()

        if new_layout is None:
            self.layout = None
            self.explosions.clear()
            return

        if old_layout is not None and old_layout.compact != new_layout.compact:
            self.explosions.clear()
            self.formation_x = new_layout.initial_x
            self.formation_y = new_layout.initial_y
            self.direction = 1
            self.cannon_x = float(new_layout.width // 2)
        elif old_layout is None:
            if not self._ever_had_layout:
                self.formation_x = new_layout.initial_x
                self.formation_y = new_layout.initial_y
                self.direction = 1
                self.cannon_x = float(new_layout.width // 2)
            if self.phase == "scan":
                right = max(0, new_layout.width - new_layout.formation_width)
                self.formation_x = max(0, min(right, self.formation_x))
                self.formation_y = max(
                    new_layout.initial_y, min(new_layout.max_y, self.formation_y)
                )
            self.cannon_x = max(
                float(new_layout.cannon_min_center),
                min(float(new_layout.cannon_max_center), self.cannon_x),
            )
        elif self.phase == "scan":
            right = max(0, new_layout.width - new_layout.formation_width)
            self.formation_x = max(0, min(right, self.formation_x))
            self.formation_y = max(
                new_layout.initial_y, min(new_layout.max_y, self.formation_y)
            )
            self.cannon_x = max(
                float(new_layout.cannon_min_center),
                min(float(new_layout.cannon_max_center), self.cannon_x),
            )
        else:
            self.cannon_x = max(
                float(new_layout.cannon_min_center),
                min(float(new_layout.cannon_max_center), self.cannon_x),
            )
        self._ever_had_layout = True
        if self.phase == "scan" and not self.bunkers_removed:
            self._configure_bunkers(new_layout)
        else:
            self.bunkers = []
        self.layout = new_layout

    def _configure_bunkers(self, new_layout: ArcadeLayout) -> None:
        if len(self.bunkers) == len(new_layout.bunkers):
            for bunker, (bx, by) in zip(self.bunkers, new_layout.bunkers):
                bunker.x_px = bx * 2
                bunker.y_px = by * 4
            return
        self.bunkers = [
            BunkerState.from_bitmap(bx * 2, by * 4, new_layout.bunker_sprite)
            for bx, by in new_layout.bunkers
        ]

    def resize(self, width: int, height: int) -> None:
        self.configure(width, height)

    def alive_count(self) -> int:
        return sum(1 for row in self.alive for value in row if value)

    # ------------------------------------------------------------------
    # Real progress and verification progress
    # ------------------------------------------------------------------
    def record_progress(
        self,
        event,
        *,
        earned: int | None = None,
        total: int | None = None,
        phase: str | None = None,
        ok: bool | None = None,
        check_id: str | None = None,
        detail: str | None = None,
    ) -> None:
        if self.exit_active:
            return
        label = str(event)
        event_phase = getattr(event, "phase", phase or "scan")
        event_earned = getattr(event, "earned", earned)
        event_total = getattr(event, "total", total)
        event_ok = getattr(event, "ok", ok)
        event_check = getattr(event, "check_id", check_id)
        event_detail = getattr(event, "detail", detail)
        if event_phase == "verify":
            self._record_verification_progress(
                label,
                event_ok,
                event_check,
                event_detail,
                event_total,
            )
            return
        if event_phase != "scan" or self.phase != "scan" or self.verification_failed:
            return
        self.progress_events.append(label)
        if event_earned is None:
            # Legacy direct single-event use: one earned shot, capped at the
            # formation total; normal collection always sends weighted work.
            if self.scan_shots_earned < self.total_aliens:
                self.scan_shots_earned += 1
                self.pending_shots += 1
            return
        try:
            earned_units = max(0, int(event_earned))
            total_units = max(1, int(event_total or self.scan_work_total))
        except (TypeError, ValueError):
            return
        if total_units != self.scan_work_total:
            self.scan_work_total = total_units
        self.scan_work_completed = min(
            self.scan_work_total, self.scan_work_completed + earned_units
        )
        earned_shots = min(
            self.total_aliens,
            (self.scan_work_completed * self.total_aliens) // self.scan_work_total,
        )
        newly_earned = max(0, earned_shots - self.scan_shots_earned)
        if newly_earned:
            self.scan_shots_earned += newly_earned
            self.pending_shots += newly_earned

    def _record_verification_progress(
        self,
        label: str,
        ok: bool | None,
        check_id: str | None,
        detail: str | None,
        total: int | None,
    ) -> None:
        key = check_id or label
        if key in self.verification_seen:
            return
        self.verification_seen.add(key)
        try:
            total_checks = max(1, int(total or self.verification_total))
        except (TypeError, ValueError):
            total_checks = self.verification_total
        self.verification_total = max(self.verification_total, total_checks)
        if ok:
            if self.boss_pending_damage < self.boss_max_hp:
                self.boss_pending_damage += 1
        else:
            self.verification_failed = True
            message = f"{label}: {detail or 'verification check failed'}"
            if message not in self.verification_failure_details:
                self.verification_failure_details.append(message)

    def verification_finished(self, result: dict) -> None:
        if not isinstance(result, dict):
            result = {"ok": False, "failures": ["verification returned no result"]}
        self.verification_done = True
        self.verification_ok = bool(result.get("ok"))
        try:
            self.verification_total = max(1, int(result.get("total", self.verification_total)))
        except (TypeError, ValueError):
            pass
        if not self.verification_ok:
            self.verification_failed = True
            for failure in result.get("failures") or []:
                text = str(failure)
                if text not in self.verification_failure_details:
                    self.verification_failure_details.append(text)
            if not self.verification_failure_details:
                self.verification_failure_details.append("diagnostic report verification failed")

    def mark_diagnostic_done(self) -> None:
        self.diagnostic_done = True

    def start_exit(self) -> None:
        self.exit_active = True
        self.exit_finished = False
        self.exit_elapsed = 0.0
        self.projectile = None
        self.boss_projectile = None
        self.active_target = None
        self.pending_shots = 0
        self.boss_pending_damage = 0
        self.explosions.clear()
        self.alien_projectiles.clear()

    def advance_exit(self, dt: float) -> None:
        if not self.exit_active or self.exit_finished:
            return
        self.exit_elapsed += max(0.0, dt)
        if self.exit_elapsed >= EXIT_FRAMES * EXIT_FRAME_DURATION:
            self.exit_finished = True

    def exit_frame_index(self) -> int:
        return min(EXIT_FRAMES - 1, int(self.exit_elapsed / EXIT_FRAME_DURATION))

    # ------------------------------------------------------------------
    # Normal Space Invaders scan
    # ------------------------------------------------------------------
    def _march_step(self) -> None:
        layout = self.layout
        if layout is None:
            return
        right = max(0, layout.width - layout.formation_width)
        next_x = self.formation_x + self.direction
        if next_x < 0 or next_x > right:
            self.direction *= -1
            if self.formation_y < layout.max_y:
                self.formation_y += 1
        else:
            self.formation_x = next_x
        self.animation_frame ^= 1

    def _select_target(self) -> None:
        layout = self.layout
        if layout is None or self.pending_shots <= 0:
            return
        best = None
        best_key = None
        for row in range(self.rows):
            for col in range(self.cols):
                if not self.alive[row][col]:
                    continue
                center_x = (
                    self.formation_x + col * (layout.sprite_w + layout.gap_x)
                    + layout.sprite_w // 2
                )
                key = (-row, abs(center_x - self.cannon_x), col)
                if best_key is None or key < best_key:
                    best_key = key
                    best = (row, col, center_x)
        if best is None:
            return
        row, col, center_x = best
        self.active_target = {
            "row": row,
            "col": col,
            "x": center_x,
            "top": self.formation_y + row * (layout.sprite_h + layout.gap_y),
        }
        if self.pending_shots > 0:
            self.pending_shots -= 1

    def _hit_target(self, projectile: Projectile) -> None:
        layout = self.layout
        if layout is None:
            self.projectile = None
            return
        row, col = projectile.target_row, projectile.target_col
        if 0 <= row < self.rows and 0 <= col < self.cols and self.alive[row][col]:
            if self.alive_count() <= 1 and not self.diagnostic_done:
                # Keep the final invader until diagnostic collection reports
                # completion; the earned kill stays queued.
                self.pending_shots += 1
                self.projectile = None
                return
            self.alive[row][col] = False
            points = 30 if row == 0 else 20 if row <= 2 else 10
            self.score += points
            if self.score > self.hiscore:
                self.hiscore = self.score
            cx = (
                self.formation_x + col * (layout.sprite_w + layout.gap_x)
                + layout.sprite_w // 2
            ) * 2
            cy = (
                self.formation_y + row * (layout.sprite_h + layout.gap_y)
            ) * 4 + 4
            self.explosions.append(Explosion(cx=cx, cy=cy))
        self.projectile = None

    def _bunker_intact_at(self, x_px: int, y_px: int) -> bool:
        return any(bunker.intact_at(x_px, y_px) for bunker in self.bunkers)

    def _damage_bunker_at(self, x_px: int, y_px: int, offsets) -> None:
        for bunker in self.bunkers:
            if bunker.intact_at(x_px, y_px):
                bunker.damage_at(x_px, y_px, offsets)
                return

    def _player_shot_hits_bunker(self, x_px: int, old_top_px: int,
                                 new_top_px: int) -> bool:
        for py in range(old_top_px - 1, new_top_px - 1, -1):
            if self._bunker_intact_at(x_px, py):
                self._damage_bunker_at(x_px, py, PLAYER_BUNKER_DAMAGE)
                return True
        return False

    def _alien_shot_hits_bunker(self, shot: AlienProjectile,
                                old_y_px: float, new_y_px: float) -> bool:
        x_px = int(round(shot.x_px)) + 1
        old_lead = int(round(old_y_px)) + 3
        new_lead = int(round(new_y_px)) + 3
        for py in range(old_lead + 1, new_lead + 1):
            if self._bunker_intact_at(x_px, py):
                self._damage_bunker_at(x_px, py, ALIEN_BUNKER_DAMAGE)
                return True
        return False

    def _spawn_alien_shot(self) -> bool:
        layout = self.layout
        if layout is None or not self.bunkers:
            return False
        live = [
            (row, col)
            for row in range(self.rows)
            for col in range(self.cols)
            if self.alive[row][col]
        ]
        if not live:
            return False
        bunker = self.bunkers[self.alien_shot_count % len(self.bunkers)]
        target_center_px = bunker.x_px + bunker.width // 2
        target_center_cell = target_center_px / 2.0
        source = min(
            live,
            key=lambda rc: (
                abs(
                    self.formation_x
                    + rc[1] * (layout.sprite_w + layout.gap_x)
                    + layout.sprite_w // 2
                    - target_center_cell
                ),
                -rc[0],
                rc[1],
            ),
        )
        row, col = source
        top_cell = self.formation_y + row * (layout.sprite_h + layout.gap_y)
        self.alien_projectiles.append(
            AlienProjectile(
                x_px=float(target_center_px - 1),
                y_px=float((top_cell + layout.sprite_h) * 4),
            )
        )
        self.alien_shot_count += 1
        return True

    def _advance_alien_projectiles(self, dt: float) -> None:
        layout = self.layout
        if layout is None:
            self.alien_projectiles.clear()
            return
        remaining: list[AlienProjectile] = []
        ground_px = layout.ground_y * 4
        for shot in self.alien_projectiles:
            old_y = shot.y_px
            shot.y_px += ALIEN_SHOT_SPEED_PX * max(0.0, dt)
            if self._alien_shot_hits_bunker(shot, old_y, shot.y_px):
                continue
            if shot.y_px <= ground_px:
                remaining.append(shot)
        self.alien_projectiles = remaining

    def _advance_shot(self, dt: float) -> None:
        layout = self.layout
        if layout is None:
            return
        if self.projectile is not None:
            projectile = self.projectile
            old_y = projectile.y
            projectile.y -= SHOT_SPEED * max(0.0, dt)
            if self._player_shot_hits_bunker(
                int(round(projectile.x * 2)),
                int(round(old_y * 4)),
                int(round(projectile.y * 4)),
            ):
                self.projectile = None
                # A blocked shot did not kill an alien: keep the earned kill
                # queued so it retries through the progressively opened hole.
                self.pending_shots += 1
                return
            hit_y = projectile.target_top + layout.sprite_h - 1
            if projectile.y <= hit_y:
                self._hit_target(projectile)
            return
        if self.active_target is None:
            return
        target = self.active_target
        delta = target["x"] - self.cannon_x
        step = AIM_SPEED * max(0.0, dt)
        if abs(delta) <= max(step, 0.01):
            self.cannon_x = float(target["x"])
            if self.alive[target["row"]][target["col"]]:
                self.projectile = Projectile(
                    x=float(target["x"]),
                    y=float(layout.cannon_y - 1),
                    target_row=target["row"],
                    target_col=target["col"],
                    target_top=target["top"],
                )
                self.fire_cooldown = SHOT_FIRE_INTERVAL
            self.active_target = None
        else:
            self.cannon_x += step if delta > 0 else -step
            self.cannon_x = max(
                float(layout.cannon_min_center),
                min(float(layout.cannon_max_center), self.cannon_x),
            )

    def _advance_scan(self, dt: float) -> None:
        if self.projectile is None and self.active_target is None:
            self.march_timer += dt
            while self.march_timer >= MARCH_INTERVAL:
                self.march_timer -= MARCH_INTERVAL
                self._march_step()
        if not self.diagnostic_done and self.layout is not None:
            self.alien_shot_timer += dt
            while (
                self.alien_shot_timer >= ALIEN_SHOT_INTERVAL
                and len(self.alien_projectiles) < 3
            ):
                self.alien_shot_timer -= ALIEN_SHOT_INTERVAL
                if not self._spawn_alien_shot():
                    break
            if len(self.alien_projectiles) >= 3:
                self.alien_shot_timer = min(self.alien_shot_timer, ALIEN_SHOT_INTERVAL)
        self._advance_alien_projectiles(dt)
        self.fire_cooldown = max(0.0, self.fire_cooldown - dt)
        can_remove_last = self.diagnostic_done or self.alive_count() > 1
        if (
            self.projectile is None
            and self.active_target is None
            and self.pending_shots > 0
            and self.fire_cooldown <= 0
            and can_remove_last
        ):
            self._select_target()
        self._advance_shot(dt)

    def _scan_encounter_complete(self) -> bool:
        return (
            self.diagnostic_done
            and self.scan_shots_earned >= self.total_aliens
            and self.alive_count() == 0
            and self.pending_shots == 0
            and self.projectile is None
            and self.active_target is None
            and not self.explosions
        )

    # ------------------------------------------------------------------
    # Final boss encounter — report verification
    # ------------------------------------------------------------------
    def _boss_top_px(self, layout: ArcadeLayout, *, include_entry: bool = True) -> int:
        top_cells = BOSS_TOP_CELLS_COMPACT if layout.compact else BOSS_TOP_CELLS_FULL
        target_top = top_cells * 4
        if include_entry and self.phase == "boss_enter":
            progress = min(1.0, self.boss_enter_elapsed / max(0.01, BOSS_ENTER_DURATION))
            start_top = target_top - BOSS_ENTRY_OFFSET_PX
            return int(round(start_top + (target_top - start_top) * progress))
        return target_top

    def _boss_center_px(self, layout: ArcadeLayout) -> float:
        amplitude = BOSS_SWAY_COMPACT_PX if layout.compact else BOSS_SWAY_FULL_PX
        return layout.width + math.sin(self.boss_sway_phase) * amplitude

    def _start_boss(self) -> None:
        self.phase = "boss_enter"
        self.bunkers = []
        self.bunkers_removed = True
        self.alien_projectiles.clear()
        self.active_target = None
        self.projectile = None
        self.explosions.clear()
        self.boss_enter_elapsed = 0.0
        self.boss_sway_phase = 0.0
        self.boss_damage_reaction = 0.0
        self.boss_projectile = None
        self.boss_hit_count = 0
        self.boss_max_hp = max(1, self.verification_total)
        self.boss_hp = self.boss_max_hp
        if self.layout is not None:
            self.cannon_x = float(self.layout.width // 2)

    def _start_victory(self) -> None:
        self.phase = "victory"
        self.victory_elapsed = 0.0
        self.boss_projectile = None
        self.boss_pending_damage = 0
        self.boss_damage_reaction = 0.0
        self.explosions.clear()

    def _hit_boss(self, projectile: BossProjectile) -> None:
        self.boss_projectile = None
        if self.verification_failed or self.boss_hp <= 0:
            return
        layout = self.layout
        if layout is None:
            return
        self.boss_hp -= 1
        self.boss_hit_count += 1
        self.boss_damage_reaction = BOSS_DAMAGE_REACTION
        top = self._boss_top_px(layout, include_entry=False)
        self.explosions.append(
            Explosion(
                cx=int(round(projectile.x_px)),
                cy=top + len(BOSS_BITMAP) // 2,
                duration=EXPLOSION_DURATION,
            )
        )
        if (
            self.boss_hp <= 0
            and self.verification_done
            and self.verification_ok
            and not self.verification_failed
        ):
            self._start_victory()

    def _advance_boss(self, dt: float) -> None:
        layout = self.layout
        if layout is None:
            return
        self.boss_sway_phase += dt * BOSS_SWAY_SPEED
        self.boss_damage_reaction = max(0.0, self.boss_damage_reaction - dt)
        self.fire_cooldown = max(0.0, self.fire_cooldown - dt)
        if self.boss_projectile is not None:
            projectile = self.boss_projectile
            projectile.y_px -= BOSS_SHOT_SPEED_PX * max(0.0, dt)
            center_x = self._boss_center_px(layout)
            top = self._boss_top_px(layout, include_entry=False)
            if projectile.y_px <= top + len(BOSS_BITMAP) - 1:
                if abs(projectile.x_px - center_x) <= len(BOSS_BITMAP[0]) // 2:
                    self._hit_boss(projectile)
                    return
                if projectile.y_px < top:
                    # The boss swayed out of the way.  A verification hit is
                    # genuine earned work, so return it to the queue rather
                    # than silently losing it; the cannon will fire again.
                    self.boss_projectile = None
                    self.boss_pending_damage += 1
                    self.fire_cooldown = SHOT_FIRE_INTERVAL
            return
        final_hit_allowed = (
            self.verification_done
            and self.verification_ok is True
            and not self.verification_failed
        )
        can_fire_boss = self.boss_hp > 1 or final_hit_allowed
        if self.boss_pending_damage > 0 and self.fire_cooldown <= 0 and can_fire_boss:
            target_cell = self._boss_center_px(layout) / 2.0
            delta = target_cell - self.cannon_x
            step = AIM_SPEED * max(0.0, dt)
            if abs(delta) <= max(step, 0.01):
                self.cannon_x = target_cell
                self.boss_projectile = BossProjectile(
                    x_px=round(self.cannon_x * 2),
                    y_px=float((layout.cannon_y - 1) * 4),
                )
                self.boss_pending_damage -= 1
                self.fire_cooldown = SHOT_FIRE_INTERVAL
            else:
                self.cannon_x += step if delta > 0 else -step
                self.cannon_x = max(
                    float(layout.cannon_min_center),
                    min(float(layout.cannon_max_center), self.cannon_x),
                )
        if (
            self.boss_hp <= 0
            and self.verification_done
            and self.verification_ok
            and not self.verification_failed
        ):
            self._start_victory()

    # ------------------------------------------------------------------
    # Frame update
    # ------------------------------------------------------------------
    def advance(self, dt: float) -> None:
        dt = max(0.0, float(dt))
        if dt <= 0:
            return
        if self.exit_active:
            self.advance_exit(dt)
            return
        if self.layout is None or self.finalized:
            return
        if self.verification_failed:
            return
        if self.phase == "victory":
            self.victory_elapsed += dt
            if self.victory_elapsed >= BOSS_VICTORY_DURATION:
                self.finalized = True
            return
        remaining_explosions = []
        for explosion in self.explosions:
            explosion.elapsed += dt
            if explosion.elapsed < explosion.duration:
                remaining_explosions.append(explosion)
        self.explosions = remaining_explosions
        if self.phase == "scan":
            self._advance_scan(dt)
            if self._scan_encounter_complete():
                self._start_boss()
        elif self.phase == "boss_enter":
            self.boss_sway_phase += dt * BOSS_SWAY_SPEED
            self.boss_enter_elapsed += dt
            if self.boss_enter_elapsed >= BOSS_ENTER_DURATION:
                self.phase = "boss"
        elif self.phase == "boss":
            self._advance_boss(dt)


# ----------------------------------------------------------------------
# Pure renderers
# ----------------------------------------------------------------------
def _pixel(unicode: bool) -> str:
    return PIXEL_FILLED_UNICODE if unicode else PIXEL_FILLED


def _ground_char(unicode: bool) -> str:
    return GROUND_UNICODE if unicode else GROUND_ASCII


def _too_small_frame(width: int, height: int) -> Frame:
    canvas = Canvas(width, height)
    lines = [
        "TERMINAL TOO SMALL",
        f"Resize to at least {COMPACT_MIN_WIDTH}x{COMPACT_MIN_HEIGHT}",
        "Ctrl-C: Interrupt",
    ]
    start_y = max(0, (height - len(lines)) // 2)
    for index, line in enumerate(lines):
        canvas.put_centered(start_y + index, line, STYLE_WHITE)
    return canvas.frame()


def alien_bitmap(row: int, frame: int = 0):
    """Return the classic bitmap for a formation row and walking frame."""
    if row == 0:
        return SQUID_FRAMES[frame & 1]
    if row in (1, 2):
        return CRAB_FRAMES[frame & 1]
    return OCTOPUS_FRAMES[frame & 1]


def _draw_exit_cannon_layers(white_layer: PixelLayer, red_layer: PixelLayer,
                             green_layer: PixelLayer, game: SpaceInvadersGame,
                             layout: ArcadeLayout) -> None:
    frame = game.exit_frame_index()
    cx = int(round(game.cannon_x * 2))
    cy = layout.cannon_y * 4
    if frame == 0:
        green_layer.put_bitmap(cx - CANNON_CENTER_OFFSET_PX, cy, layout.cannon_sprite)
        # Initial impact flash in the same lower-screen green overlay region.
        green_layer.put_bitmap(cx - 1, cy + 4, ("###", "###", "###"))
        return
    bitmap = PLAYER_DESTRUCTION_FRAMES[min(len(PLAYER_DESTRUCTION_FRAMES) - 1, frame - 1)]
    green_layer.put_bitmap(cx - CANNON_CENTER_OFFSET_PX, cy, bitmap)


def _overlay_style_for_y(layout: ArcadeLayout, y_px: float) -> str:
    """Authentic overlay coloring by vertical screen region."""
    red_bottom = (layout.initial_y + layout.sprite_h) * 4
    green_top = layout.bunkers[0][1] * 4
    if y_px < red_bottom:
        return STYLE_RED
    if y_px >= green_top:
        return STYLE_GREEN
    return STYLE_WHITE


def _draw_boss_hp(canvas: Canvas, game: SpaceInvadersGame, width: int) -> None:
    total = max(1, game.boss_max_hp)
    filled = max(0, min(total, game.boss_hp))
    prefix = "BOSS HP ["
    segments = " ".join("#" if index < filled else "." for index in range(total))
    suffix = "]"
    text_width = len(prefix) + len(segments) + len(suffix)
    x = max(0, (width - text_width) // 2)
    y = 2
    canvas.put(x, y, prefix, STYLE_WHITE)
    cursor = x + len(prefix)
    for index in range(total):
        segment = "#" if index < filled else "."
        style = STYLE_RED if index < filled else STYLE_WHITE
        canvas.put(cursor, y, segment, style)
        cursor += 1
        if index != total - 1:
            canvas.put(cursor, y, " ", STYLE_WHITE)
            cursor += 1
    canvas.put(cursor, y, suffix, STYLE_WHITE)


def _draw_status_bar(canvas: Canvas, game: SpaceInvadersGame, width: int) -> None:
    canvas.put(0, 0, " " * width, STYLE_RED_BG)
    canvas.put(1, 0, f"SCORE {game.score:05d}", STYLE_RED_BG)
    canvas.put_centered(0, f"HI-SCORE {game.hiscore:05d}", STYLE_RED_BG)
    lives_text = f"LIVES {PLAYER_LIVES}"
    canvas.put(max(1, width - len(lives_text) - 1), 0, lives_text, STYLE_RED_BG)


def _render_scan_frame(game: SpaceInvadersGame, layout: ArcadeLayout,
                       width: int, height: int, unicode: bool) -> Frame:
    canvas = Canvas(width, height)
    white_layer = PixelLayer(width, height)
    red_layer = PixelLayer(width, height)
    green_layer = PixelLayer(width, height)

    for row in range(game.rows):
        bitmap = alien_bitmap(row, game.animation_frame)
        native_width = len(bitmap[0])
        x_offset = (layout.sprite_w * 2 - native_width) // 2
        for col in range(game.cols):
            if not game.alive[row][col]:
                continue
            cell_x = game.formation_x + col * (layout.sprite_w + layout.gap_x)
            cell_y = game.formation_y + row * (layout.sprite_h + layout.gap_y)
            white_layer.put_bitmap(cell_x * 2 + x_offset, cell_y * 4, bitmap)
    for explosion in game.explosions:
        bitmap = ALIEN_EXPLOSION_FRAMES[explosion.frame_index]
        pattern_w = max(len(row) for row in bitmap)
        pattern_h = len(bitmap)
        style = _overlay_style_for_y(layout, explosion.cy)
        layer = red_layer if style == STYLE_RED else (
            green_layer if style == STYLE_GREEN else white_layer
        )
        layer.put_bitmap(
            explosion.cx - pattern_w // 2,
            explosion.cy - pattern_h // 2,
            bitmap,
        )

    shot_layers = {
        STYLE_WHITE: PixelLayer(width, height),
        STYLE_RED: PixelLayer(width, height),
        STYLE_GREEN: PixelLayer(width, height),
    }
    if game.projectile is not None:
        shot_x = int(round(game.projectile.x * 2))
        shot_y = int(round(game.projectile.y * 4))
        shot_style = _overlay_style_for_y(layout, shot_y)
        shot_layers[shot_style].put_bitmap(shot_x, shot_y, PLAYER_SHOT_BITMAP)
    for alien_shot in game.alien_projectiles:
        style = _overlay_style_for_y(layout, alien_shot.y_px + 2)
        shot_layers[style].put_bitmap(
            int(round(alien_shot.x_px)),
            int(round(alien_shot.y_px)),
            ALIEN_SHOT_BITMAP,
        )

    for bunker in game.bunkers:
        bitmap = [
            "".join("#" if intact else "." for intact in row)
            for row in bunker.pixels
        ]
        green_layer.put_bitmap(bunker.x_px, bunker.y_px, bitmap)

    if game.exit_active or game.exit_finished:
        _draw_exit_cannon_layers(white_layer, red_layer, green_layer, game, layout)
    else:
        cannon_cx = int(round(game.cannon_x * 2))
        green_layer.put_bitmap(cannon_cx - CANNON_CENTER_OFFSET_PX, layout.cannon_y * 4, layout.cannon_sprite)
    white_layer.draw_to_canvas(canvas, STYLE_WHITE, unicode)
    red_layer.draw_to_canvas(canvas, STYLE_RED, unicode)
    for style in (STYLE_WHITE, STYLE_RED, STYLE_GREEN):
        shot_layers[style].draw_to_canvas(canvas, style, unicode)
    green_layer.draw_to_canvas(canvas, STYLE_GREEN, unicode)

    _draw_status_bar(canvas, game, width)
    ground = _ground_char(unicode) * max(0, width - 2)
    canvas.put(1, layout.ground_y, ground, STYLE_GREEN)
    return canvas.frame()


def _render_boss_frame(game: SpaceInvadersGame, layout: ArcadeLayout,
                       width: int, height: int, unicode: bool) -> Frame:
    canvas = Canvas(width, height)
    white_layer = PixelLayer(width, height)
    red_layer = PixelLayer(width, height)
    green_layer = PixelLayer(width, height)

    for explosion in game.explosions:
        bitmap = ALIEN_EXPLOSION_FRAMES[explosion.frame_index]
        pattern_w = max(len(row) for row in bitmap)
        pattern_h = len(bitmap)
        style = _overlay_style_for_y(layout, explosion.cy)
        layer = red_layer if style == STYLE_RED else (
            green_layer if style == STYLE_GREEN else white_layer
        )
        layer.put_bitmap(
            explosion.cx - pattern_w // 2,
            explosion.cy - pattern_h // 2,
            bitmap,
        )

    boss_center = game._boss_center_px(layout)
    boss_top = game._boss_top_px(layout, include_entry=(game.phase == "boss_enter"))
    boss_left = int(round(boss_center - len(BOSS_BITMAP[0]) / 2))
    boss_layer = red_layer if game.boss_damage_reaction > 0 else white_layer
    boss_layer.put_bitmap(boss_left, boss_top, BOSS_BITMAP)

    shot_layers = {
        STYLE_WHITE: PixelLayer(width, height),
        STYLE_RED: PixelLayer(width, height),
        STYLE_GREEN: PixelLayer(width, height),
    }
    if game.boss_projectile is not None:
        shot = game.boss_projectile
        style = _overlay_style_for_y(layout, shot.y_px)
        shot_layers[style].put_bitmap(
            int(round(shot.x_px)), int(round(shot.y_px)), PLAYER_SHOT_BITMAP
        )

    if game.exit_active or game.exit_finished:
        _draw_exit_cannon_layers(white_layer, red_layer, green_layer, game, layout)
    else:
        cannon_cx = int(round(game.cannon_x * 2))
        green_layer.put_bitmap(cannon_cx - CANNON_CENTER_OFFSET_PX, layout.cannon_y * 4, layout.cannon_sprite)

    white_layer.draw_to_canvas(canvas, STYLE_WHITE, unicode)
    red_layer.draw_to_canvas(canvas, STYLE_RED, unicode)
    for style in (STYLE_WHITE, STYLE_RED, STYLE_GREEN):
        shot_layers[style].draw_to_canvas(canvas, style, unicode)
    green_layer.draw_to_canvas(canvas, STYLE_GREEN, unicode)

    _draw_status_bar(canvas, game, width)
    _draw_boss_hp(canvas, game, width)
    ground = _ground_char(unicode) * max(0, width - 2)
    canvas.put(1, layout.ground_y, ground, STYLE_GREEN)
    return canvas.frame()


def _render_victory_frame(game: SpaceInvadersGame, layout: ArcadeLayout,
                          width: int, height: int, unicode: bool) -> Frame:
    canvas = Canvas(width, height)
    white_layer = PixelLayer(width, height)
    red_layer = PixelLayer(width, height)
    green_layer = PixelLayer(width, height)
    center_x = int(round(layout.width))
    top = game._boss_top_px(layout, include_entry=False)
    center_y = top + len(BOSS_BITMAP) // 2
    bursts = (
        (0, 0, 0),
        (-12, -3, 1),
        (12, 2, 2),
        (-6, 6, 1),
        (9, -6, 0),
    )
    if game.victory_elapsed < VICTORY_BOSS_VISIBLE_SECONDS:
        red_layer.put_bitmap(center_x - len(BOSS_BITMAP[0]) // 2, top, BOSS_BITMAP)
    for index, (dx, dy, frame_offset) in enumerate(bursts):
        if game.victory_elapsed < index * VICTORY_BURST_STAGGER_SECONDS:
            continue
        bitmap = ALIEN_EXPLOSION_FRAMES[
            (int(game.victory_elapsed * VICTORY_BURST_FRAMES_PER_SECOND) + frame_offset)
            % len(ALIEN_EXPLOSION_FRAMES)
        ]
        pattern_w = max(len(row) for row in bitmap)
        pattern_h = len(bitmap)
        target_layer = red_layer if index % 2 else white_layer
        target_layer.put_bitmap(
            center_x + dx - pattern_w // 2,
            center_y + dy - pattern_h // 2,
            bitmap,
        )
    cannon_cx = int(round(game.cannon_x * 2))
    green_layer.put_bitmap(cannon_cx - CANNON_CENTER_OFFSET_PX, layout.cannon_y * 4, layout.cannon_sprite)
    white_layer.draw_to_canvas(canvas, STYLE_WHITE, unicode)
    red_layer.draw_to_canvas(canvas, STYLE_RED, unicode)
    green_layer.draw_to_canvas(canvas, STYLE_GREEN, unicode)

    _draw_status_bar(canvas, game, width)
    canvas.put_centered(max(0, height // 2), "SCAN COMPLETE", STYLE_WHITE)
    ground = _ground_char(unicode) * max(0, width - 2)
    canvas.put(1, layout.ground_y, ground, STYLE_GREEN)
    return canvas.frame()


def render_game_frame(game: SpaceInvadersGame, width: int, height: int,
                      *, unicode: bool = True) -> Frame:
    if width != game.width or height != game.height or game.layout is None:
        game.configure(width, height)
    layout = game.layout
    if layout is None:
        return _too_small_frame(width, height)
    if game.phase == "victory" and not (game.exit_active or game.exit_finished):
        return _render_victory_frame(game, layout, width, height, unicode)
    if game.phase in ("boss_enter", "boss"):
        return _render_boss_frame(game, layout, width, height, unicode)
    return _render_scan_frame(game, layout, width, height, unicode)


def _wrap_line(line: str, width: int) -> list[str]:
    width = max(1, width)
    if not line:
        return [""]
    if not isinstance(line, str):
        line = str(line)
    stripped = line.rstrip()
    indent = stripped[:len(stripped) - len(stripped.lstrip())]
    text = stripped.lstrip()
    if not text:
        return [""]
    available = max(1, width - len(indent))
    chunks = textwrap.wrap(
        text,
        width=available,
        break_long_words=True,
        break_on_hyphens=False,
    ) or [""]
    return [indent + chunk for chunk in chunks]


@dataclass
class PauseMenu:
    prompt: str
    options: list[str] = field(default_factory=list)
    body: list[str] = field(default_factory=list)
    selected: int = 0
    scroll: int = 0
    scrollable: bool = False
    footer: list[str] = field(default_factory=lambda: ["Enter: Select", "Esc: Back"])
    allow_back: bool = True

    def move(self, delta: int) -> None:
        if not self.options:
            return
        self.selected = (self.selected + delta) % len(self.options)

    def selected_option(self) -> str | None:
        if not self.options:
            return None
        self.selected = max(0, min(len(self.options) - 1, self.selected))
        return self.options[self.selected]


def render_opening_screen(selected: int, width: int, height: int,
                         *, unicode: bool = True) -> Frame:
    canvas = Canvas(width, height)
    selected = 0 if selected == 0 else 1
    lines = [
        ("RTL8126 DOCTOR", STYLE_WHITE),
        ("", STYLE_WHITE),
        ("NETWORK DIAGNOSTICS", STYLE_WHITE),
        ("& REPAIR", STYLE_WHITE),
        ("", STYLE_WHITE),
        (("> PLAY" if selected == 0 else "  PLAY"), STYLE_GREEN if selected == 0 else STYLE_WHITE),
        ("Start network scan and diagnostics", STYLE_WHITE),
        ("", STYLE_WHITE),
        (("> EXIT" if selected == 1 else "  EXIT"), STYLE_GREEN if selected == 1 else STYLE_WHITE),
        ("", STYLE_WHITE),
        ("Press ENTER to select", STYLE_WHITE),
    ]
    if height < len(lines):
        lines = lines[:max(1, height)]
    start_y = max(0, (height - len(lines)) // 2)
    for offset, (line, style) in enumerate(lines):
        canvas.put_centered(start_y + offset, line, style)
    return canvas.frame()


def render_boot_screen(width: int, height: int, *, unicode: bool = True) -> Frame:
    canvas = Canvas(width, height)
    lines = [
        ("RTL8126 DOCTOR", STYLE_WHITE),
        ("", STYLE_WHITE),
        ("NETWORK DIAGNOSTICS & REPAIR", STYLE_WHITE),
        ("", STYLE_WHITE),
        ("Initializing system...", STYLE_GREEN),
        ("Preparing network scan...", STYLE_GREEN),
    ]
    if height < len(lines):
        lines = lines[:max(1, height)]
    start_y = max(0, (height - len(lines)) // 2)
    for offset, (line, style) in enumerate(lines):
        canvas.put_centered(start_y + offset, line, style)
    return canvas.frame()


def render_pause_menu(menu: PauseMenu, width: int, height: int,
                      *, unicode: bool = True) -> Frame:
    canvas = Canvas(width, height)
    content_width = max(16, min(max(24, width - 8), 72))
    prompt_lines: list[str] = []
    for raw in str(menu.prompt).splitlines() or [""]:
        prompt_lines.extend(_wrap_line(raw, content_width))
    body_lines: list[str] = []
    for raw in menu.body:
        body_lines.extend(_wrap_line(str(raw), content_width))
    footer_lines: list[str] = []
    for raw in menu.footer:
        footer_lines.extend(_wrap_line(str(raw), content_width))
    fixed = len(prompt_lines) + len(menu.options) + len(footer_lines) + 5
    max_body = max(0, height - fixed)
    if body_lines and max_body < 1:
        max_body = 1
    if menu.scrollable:
        max_scroll = max(0, len(body_lines) - max_body)
        menu.scroll = max(0, min(menu.scroll, max_scroll))
    else:
        menu.scroll = 0
    visible_body = body_lines[menu.scroll:menu.scroll + max_body] if max_body else []
    block: list[tuple[str, str]] = [("PAUSED", STYLE_WHITE), ("", STYLE_WHITE)]
    block.extend((line, STYLE_WHITE) for line in prompt_lines)
    block.append(("", STYLE_WHITE))
    if visible_body:
        block.extend((line, STYLE_WHITE) for line in visible_body)
        block.append(("", STYLE_WHITE))
    if menu.options:
        for index, option in enumerate(menu.options):
            selected = index == menu.selected
            prefix = "> " if selected else "  "
            block.append((prefix + option, STYLE_GREEN if selected else STYLE_WHITE))
        block.append(("", STYLE_WHITE))
    if footer_lines:
        block.extend((line, STYLE_WHITE) for line in footer_lines)
    if len(block) > height:
        block = block[:height]
    start_y = max(0, (height - len(block)) // 2)
    block_x = max(0, (width - content_width) // 2)
    for offset, (line, style) in enumerate(block):
        y = start_y + offset
        if line == "PAUSED" or (not menu.options and offset < 2):
            canvas.put_centered(y, line, style)
        elif offset < 2 + len(prompt_lines) and menu.options:
            canvas.put_centered(y, line, style)
        elif line in footer_lines:
            canvas.put_centered(y, line, style)
        elif menu.options and (line.startswith("> ") or line.startswith("  ")):
            canvas.put(block_x, y, line, style)
        else:
            canvas.put(block_x, y, line, style)
    return canvas.frame()


def render_game_over_screen(game: SpaceInvadersGame, width: int, height: int,
                            *, unicode: bool = True) -> Frame:
    canvas = Canvas(width, height)
    pixel = _pixel(unicode)
    word = "GAME OVER"
    rows = [""] * 5
    for index, char in enumerate(word):
        if char == " ":
            for row_index in range(5):
                rows[row_index] += "  "
            continue
        glyph = PIXEL_FONT[char]
        for row_index in range(5):
            glyph_row = "".join(pixel if cell == "#" else " " for cell in glyph[row_index])
            rows[row_index] += glyph_row + (" " if index != len(word) - 1 else "")
    text_width = max(len(row) for row in rows)
    start_x = max(0, (width - text_width) // 2)
    start_y = max(0, height // 2 - 6)
    for row_index, row in enumerate(rows):
        canvas.put(start_x, start_y + row_index, row, STYLE_WHITE)
    canvas.put_centered(start_y + 7, "GAME OVER", STYLE_WHITE)
    canvas.put_centered(start_y + 9, f"SCORE {game.score:05d}", STYLE_WHITE)
    return canvas.frame()


# ----------------------------------------------------------------------
# Interactive controller (independent of curses for testability)
# ----------------------------------------------------------------------
def _local_cli_json(arguments: list[str], *, include_sensitive: bool = False) -> dict:
    if include_sensitive:
        arguments = [*arguments, "--include-sensitive"]
    repo_root = Path(__file__).resolve().parent.parent
    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(repo_root) + (os.pathsep + existing if existing else "")
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "rtl8126_doctor.cli", *arguments],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
    except OSError as exc:
        return {"status": "ERROR", "error": f"could not run existing CLI: {exc}"}
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        detail = (proc.stderr or proc.stdout or "").strip()
        return {
            "status": "ERROR",
            "error": detail or f"CLI exited with status {proc.returncode}",
        }
    return data if isinstance(data, dict) else {"status": "ERROR", "error": "CLI returned no JSON object"}


def default_plan_loader(*, include_sensitive: bool = False) -> dict:
    return _local_cli_json(["repair", "plan", "--json"], include_sensitive=include_sensitive)


def default_repair_runner(candidate: dict, *, include_sensitive: bool = False) -> dict:
    candidate_id = str(candidate.get("id"))
    args = ["repair", "experiment", "--candidate", candidate_id, "--json"]
    if str(candidate.get("risk")) == "HIGH":
        args.extend(["--approve-high", candidate_id])
    return _local_cli_json(args, include_sensitive=include_sensitive)


def default_revert_runner(*, include_sensitive: bool = False) -> dict:
    """Restore every currently applied repair, newest first, via existing CLI actions."""
    status_report = _local_cli_json(
        ["repair", "status", "--json"], include_sensitive=include_sensitive
    )
    if status_report.get("status") == "ERROR":
        return status_report
    pending = status_report.get("pending_recovery") or []
    recover_report: dict | None = None
    if pending:
        # An interrupted repair may still own a live change. Recover it
        # through the existing explicit recovery path before normal rollback.
        recover_report = _local_cli_json(
            ["repair", "recover", "--json"], include_sensitive=include_sensitive
        )
        if recover_report.get("status") != "RECOVERED":
            return {
                "status": recover_report.get("status", "ERROR"),
                "error": recover_report.get("error")
                or "could not recover an interrupted repair",
                "changed_configuration": bool(
                    recover_report.get("changed_configuration")
                ),
                "pending_recovery": pending,
                "recovery": recover_report,
            }
        status_report = _local_cli_json(
            ["repair", "status", "--json"], include_sensitive=include_sensitive
        )
        if status_report.get("status") == "ERROR":
            return status_report
        remaining = status_report.get("pending_recovery") or []
        if remaining:
            first = remaining[0] if isinstance(remaining[0], dict) else {}
            return {
                "status": "RECOVERY_REQUIRED",
                "error": first.get("reason")
                or "an interrupted repair still needs attention",
                "changed_configuration": bool(
                    recover_report.get("changed_configuration")
                ),
                "pending_recovery": remaining,
                "recovery": recover_report,
            }
    experiments = status_report.get("experiments") or []
    applied = [
        entry for entry in experiments
        if isinstance(entry, dict) and entry.get("status") in ("VALIDATED", "KEPT")
    ]
    recovered_changes = bool(
        recover_report and recover_report.get("changed_configuration")
    )
    if not applied:
        return {
            "status": "ROLLED_BACK" if recovered_changes else "NO_CHANGES",
            "changed_configuration": recovered_changes,
            "experiments": [],
            **({"recovery": recover_report} if recover_report else {}),
        }
    results: list[dict] = []
    for entry in reversed(applied):
        experiment_id = entry.get("experiment_id")
        if not experiment_id:
            return {
                "status": "ERROR",
                "error": "saved repair record has no experiment ID",
                "changed_configuration": recovered_changes or any(
                    bool(item.get("changed_configuration")) for item in results
                ),
                "experiments": results,
            }
        result = _local_cli_json(
            ["repair", "rollback", "--experiment", str(experiment_id), "--json"],
            include_sensitive=include_sensitive,
        )
        results.append(result)
        if result.get("status") != "ROLLED_BACK":
            return {
                "status": result.get("status", "ERROR"),
                "error": result.get("error"),
                "changed_configuration": recovered_changes or any(
                    bool(item.get("changed_configuration")) for item in results
                ),
                "experiments": results,
            }
    return {
        "status": "ROLLED_BACK",
        "changed_configuration": recovered_changes or any(
            bool(item.get("changed_configuration")) for item in results
        ),
        "experiments": results,
    }


ATTEMPT_FIX_OPTION = "[1] Attempt Suggested Fix(es)"
REVERT_ALL_OPTION = "[2] Revert All Changes"
VIEW_FINDINGS_OPTION = "[3] View Diagnostic Findings"
EXIT_MENU_OPTION = "[4] Exit"
BACK_TO_MENU_OPTION = "[1] Back to menu"
EXIT_RESULT_OPTION = "[2] Exit"
APPROVE_FIX_OPTION = "[1] Yes, attempt the fix"
CANCEL_FIX_OPTION = "[2] No, go back"


def _compact_text(value, limit: int = 240) -> str:
    if isinstance(value, dict):
        text = json.dumps(value, sort_keys=True, ensure_ascii=False)
    else:
        text = str(value)
    if len(text) > limit:
        return text[:limit - 3] + "..."
    return text


class InteractiveApp:
    """State/controller for the interactive presentation and paused dialogues."""

    def __init__(
        self,
        width: int = 90,
        height: int = 32,
        *,
        unicode: bool = True,
        include_sensitive: bool = False,
        plan_loader=None,
        repair_runner=None,
        revert_runner=None,
    ):
        self.width = width
        self.height = height
        self.unicode = unicode
        self.include_sensitive = include_sensitive
        self.game = SpaceInvadersGame(width, height)
        self.plan_loader = plan_loader or (
            lambda: default_plan_loader(include_sensitive=include_sensitive)
        )
        self.repair_runner = repair_runner or (
            lambda candidate: default_repair_runner(
                candidate, include_sensitive=include_sensitive
            )
        )
        self.revert_runner = revert_runner or (
            lambda: default_revert_runner(include_sensitive=include_sensitive)
        )
        self.report: dict | None = None
        self.error: str | None = None
        self.menu: PauseMenu | None = None
        self.mode = "opening"
        self.opening_selected = 0
        self.boot_elapsed = 0.0
        self.exit_code = 0
        self.game_over_elapsed = 0.0
        self._main_menu: PauseMenu | None = None
        self._pending_candidate: dict | None = None
        self._approval_menu: PauseMenu | None = None
        self._pending_game_size: tuple[int, int] | None = None

    # ------------------------------------------------------------------
    def resize(self, width: int, height: int) -> None:
        self.width = width
        self.height = height
        if self.menu is None and self.mode in ("loading", "exit", "game_over"):
            self.game.configure(width, height)
            self._pending_game_size = None
        else:
            # Menus must stay frozen even if the terminal is resized. Apply
            # the new size to the game only after the active view resumes.
            self._pending_game_size = (width, height)

    def _apply_pending_game_size(self) -> None:
        if self._pending_game_size is None:
            return
        if self.menu is None and self.mode in ("loading", "exit", "game_over"):
            self.game.configure(*self._pending_game_size)
            self._pending_game_size = None

    def record_progress(self, payload) -> None:
        if self.mode in ("opening", "boot", "finished", "exit", "game_over", "error"):
            return
        self.game.record_progress(payload)

    def diagnostic_finished(self, report: dict) -> None:
        if self.mode in ("opening", "boot", "finished", "exit", "game_over", "error"):
            return
        self.report = report if isinstance(report, dict) else {}
        self.game.mark_diagnostic_done()

    def _show_verification_failure(self, result: dict) -> None:
        failures = []
        if isinstance(result, dict):
            failures.extend(str(item) for item in (result.get("failures") or []))
        for detail in self.game.verification_failure_details:
            if detail not in failures:
                failures.append(detail)
        if not failures:
            failures.append("diagnostic report verification failed")
        options = ["[1] View Diagnostic Findings", "[2] Exit"] if self.report is not None else ["[1] Exit"]
        self._main_menu = None
        self._approval_menu = None
        self.menu = PauseMenu(
            prompt="Report verification failed",
            body=failures,
            options=options,
            selected=0,
            footer=["Enter: Select", "Esc: Exit"],
            allow_back=False,
        )
        self.mode = "menu"
        self.exit_code = 1

    def verification_finished(self, result: dict) -> None:
        if self.mode in ("opening", "boot", "finished", "exit", "game_over", "error"):
            return
        self.game.verification_finished(result)
        if self.game.verification_failed:
            self._show_verification_failure(result)

    def start_boot(self) -> None:
        self.mode = "boot"
        self.boot_elapsed = 0.0
        self.menu = None

    def handle_opening_key(self, key: str) -> None:
        if key in ("up", "k", "down", "j"):
            self.opening_selected = 1 - self.opening_selected
        elif key == "enter":
            if self.opening_selected == 0:
                self.start_boot()
            else:
                self.request_exit()
        elif key == "escape":
            self.request_exit()

    def diagnostic_failed(self, exc: BaseException | str) -> None:
        self.error = str(exc)
        self.exit_code = 1
        self.mode = "error"
        self._main_menu = None
        self.menu = PauseMenu(
            prompt="Diagnostic failed",
            body=[self.error],
            options=["Exit"],
            selected=0,
            footer=["Enter: Select", "Esc: Exit"],
            allow_back=False,
        )

    def interrupt(self, code: int = 130) -> None:
        # Interruption / terminal close must never play the explicit Exit
        # destruction sequence.
        self.game.exit_active = False
        self.game.exit_finished = False
        self.menu = None
        self.mode = "finished"
        self.exit_code = code

    # ------------------------------------------------------------------
    def _findings_lines(self) -> list[str]:
        report = self.report or {}
        findings = report.get("findings") or []
        if not findings:
            return ["No findings were reported from the available observations."]
        lines: list[str] = []
        for finding in findings:
            severity = str(finding.get("severity", "info")).upper()
            title = str(finding.get("title", "finding"))
            rule_id = finding.get("rule_id")
            lines.append(f"[{severity}] {title}" + (f" ({rule_id})" if rule_id else ""))
            lines.append(
                "  status="
                + str(finding.get("status", "UNKNOWN"))
                + " confidence="
                + str(finding.get("confidence", "UNKNOWN"))
            )
            for evidence in finding.get("evidence") or []:
                lines.append(f"  evidence: {evidence}")
            if finding.get("explanation"):
                lines.append(f"  {finding.get('explanation')}")
            if finding.get("next_step"):
                lines.append(f"  next: {finding.get('next_step')}")
            lines.append("")
        return lines

    def _build_main_menu(self) -> PauseMenu:
        report = self.report or {}
        assessment = report.get("assessment") or {}
        summary = assessment.get("summary") or {}
        findings = report.get("findings") or []
        counts = summary.get("severity_counts") or {}
        total = summary.get("findings_total", len(findings))
        critical = counts.get("critical", 0)
        warning = counts.get("warning", 0)
        info = counts.get("info", 0)
        body = [
            "SCAN COMPLETE",
            f"Findings: {total} (critical {critical}, warning {warning}, info {info})",
        ]
        serious = [
            finding for finding in findings
            if str(finding.get("severity")) in ("critical", "warning")
        ]
        if serious:
            for finding in serious[:2]:
                body.append(f"{str(finding.get('severity')).upper()}: {finding.get('title')}")
            if len(serious) > 2:
                body.append(f"... and {len(serious) - 2} more warnings/critical findings")
        else:
            body.append("No warning or critical findings were reported.")
        body.append("No changes have been made yet.")
        return PauseMenu(
            prompt="What would you like to do?",
            body=body,
            options=[
                ATTEMPT_FIX_OPTION,
                REVERT_ALL_OPTION,
                VIEW_FINDINGS_OPTION,
                EXIT_MENU_OPTION,
            ],
            selected=0,
            footer=["Up/Down or number keys: Choose", "Enter: Select", "Esc: Exit"],
            allow_back=False,
        )

    def _set_working(self, text: str) -> None:
        self.menu = PauseMenu(
            prompt="Working",
            body=[text],
            options=[],
            selected=0,
            footer=["Please wait"],
            allow_back=False,
        )

    def _restore_main_menu(self) -> None:
        self._approval_menu = None
        if self._main_menu is not None:
            self.menu = self._main_menu
            self.mode = "menu"
        else:
            self.request_exit()

    def request_exit(self) -> None:
        self.menu = None
        self.mode = "exit"
        self.game.start_exit()

    def _start_plan_pending(self) -> None:
        self.mode = "plan_pending"
        self._set_working("Checking which suggested fixes are available...")

    def _start_repair_pending(self) -> None:
        self.mode = "repair_pending"
        self._set_working("Running the suggested fix. This can take a few minutes...")

    def _start_revert_pending(self) -> None:
        self.mode = "revert_pending"
        self._set_working("Reverting your changes...")

    @staticmethod
    def _option_action(option: str) -> str:
        if option.startswith("[") and "] " in option:
            return option.split("] ", 1)[1].strip()
        return option

    def _select_option(self, option: str) -> None:
        action = self._option_action(option)
        if action == "Attempt Suggested Fix(es)":
            self._start_plan_pending()
            return
        if action == "Revert All Changes":
            self._start_revert_pending()
            return
        if action in ("View Diagnostic Findings", "View diagnostic findings"):
            self.menu = PauseMenu(
                prompt="Diagnostic findings",
                body=self._findings_lines(),
                options=["Back"],
                selected=0,
                scrollable=True,
                footer=["Up/Down/PageUp/PageDown: Scroll", "Esc: Back"],
                allow_back=True,
            )
            self.mode = "menu"
            return
        if action == "Exit":
            self.request_exit()
            return
        if action in ("No, go back", "Cancel"):
            self._approval_menu = None
            self._restore_main_menu()
            return
        if action in ("Back to menu", "Back"):
            self._restore_main_menu()
            return
        # Unknown option: return safely to the main menu/exit.
        self._restore_main_menu()

    def _activate_option(self, menu: PauseMenu) -> None:
        option = menu.selected_option()
        if option is None:
            return
        if menu is self._approval_menu and self._option_action(option) == "Yes, attempt the fix":
            # Affirmative option in the paused approval dialog.
            self._start_repair_pending()
            return
        self._select_option(option)

    def handle_key(self, key: str) -> None:
        if self.mode == "opening":
            self.handle_opening_key(key)
            return
        if self.mode == "finished" or self.menu is None:
            return
        menu = self.menu
        if key == "resize":
            return
        if menu.scrollable:
            if key in ("up", "k"):
                menu.scroll = max(0, menu.scroll - 1)
            elif key in ("down", "j"):
                menu.scroll += 1
            elif key in ("pageup",):
                menu.scroll = max(0, menu.scroll - 6)
            elif key in ("pagedown",):
                menu.scroll += 6
            elif key in ("escape", "enter"):
                self._restore_main_menu()
            return
        if not menu.options:
            return
        if key in ("up", "k"):
            menu.move(-1)
        elif key in ("down", "j"):
            menu.move(1)
        elif key.isdigit():
            index = int(key) - 1
            if 0 <= index < len(menu.options):
                menu.selected = index
                self._activate_option(menu)
        elif key == "enter":
            self._activate_option(menu)
        elif key == "escape":
            if menu is self._main_menu:
                self.request_exit()
            else:
                self._restore_main_menu()

    # ------------------------------------------------------------------
    # Repair plan / approval / result actions
    # ------------------------------------------------------------------
    def _pending_approval_menu(self, entry: dict) -> PauseMenu:
        candidate = entry.get("candidate") or {}
        candidate_id = candidate.get("id", "unknown")
        risk = candidate.get("risk", "MODERATE")
        body = [
            f"Suggested fix: {candidate.get('description') or candidate.get('expected_benefit') or '(see repair documentation)'}",
            f"Repair ID: {candidate_id} ({risk} risk)",
            f"What changes: {candidate.get('apply_operation') or '(existing allowlisted operation)'}",
            f"If it fails: {candidate.get('rollback_operation') or '(existing recovery path)'}",
            f"Access needed: {candidate.get('required_privileges') or 'root required for live changes'}",
            "Your current settings are saved first and restored automatically if the check fails. Nothing is saved across reboots automatically.",
            "If this menu was not started with sudo, it will stop before changing anything.",
        ]
        if risk == "HIGH":
            body.append("High risk: continuing records your approval for this repair only.")
        return PauseMenu(
            prompt="Attempt this suggested fix?",
            body=body,
            options=[APPROVE_FIX_OPTION, CANCEL_FIX_OPTION],
            selected=1,
            footer=["Up/Down or number keys: Choose", "Enter: Select", "Esc: Back"],
            allow_back=True,
        )

    def _show_repair_plan(self, plan_report: dict) -> None:
        if not isinstance(plan_report, dict) or not isinstance(plan_report.get("plan"), dict):
            error = "Could not prepare a repair plan."
            if isinstance(plan_report, dict) and plan_report.get("error"):
                error = str(plan_report["error"])
            self.menu = PauseMenu(
                prompt="Suggested fix unavailable",
                body=[error],
                options=[BACK_TO_MENU_OPTION, EXIT_RESULT_OPTION],
                selected=0,
                footer=["Up/Down or number keys: Choose", "Enter: Select", "Esc: Back"],
                allow_back=True,
            )
            self.mode = "menu"
            return
        plan = plan_report.get("plan") or {}
        entries = plan.get("candidates") or []
        selected = next(
            (
                entry for entry in entries
                if entry.get("eligible")
                and (entry.get("candidate") or {}).get("risk") != "CRITICAL"
            ),
            None,
        )
        if selected is None:
            body = [
                "No suggested fix is currently available for this system.",
                "No changes have been made.",
            ]
            for entry in entries[:3]:
                candidate = entry.get("candidate") or {}
                reasons = entry.get("reasons") or []
                if reasons:
                    body.append(f"{candidate.get('id', 'repair')}: {reasons[0]}")
            self.menu = PauseMenu(
                prompt="No suggested fix available",
                body=body,
                options=[BACK_TO_MENU_OPTION, EXIT_RESULT_OPTION],
                selected=0,
                footer=["Up/Down or number keys: Choose", "Enter: Select", "Esc: Back"],
                allow_back=True,
            )
            self.mode = "menu"
            return
        self._pending_candidate = selected.get("candidate") or {}
        self._approval_menu = self._pending_approval_menu(selected)
        self.menu = self._approval_menu
        self.mode = "menu"

    def execute_pending_plan(self) -> None:
        if self.mode != "plan_pending":
            return
        try:
            plan_report = self.plan_loader()
        except Exception as exc:
            plan_report = {"status": "ERROR", "error": str(exc)}
        self._show_repair_plan(plan_report)

    def _show_repair_result(self, result: dict) -> None:
        status = str(result.get("status", "UNKNOWN"))
        changed = bool(result.get("changed_configuration"))
        body = [f"Status: {status}", f"Changed configuration: {'yes' if changed else 'no'}"]
        error = result.get("error")
        if error:
            body.append(f"Error: {error}")
        experiment = result.get("experiment") if isinstance(result.get("experiment"), dict) else {}
        if experiment.get("error"):
            body.append(f"Repair error: {experiment['error']}")
        if experiment.get("rollback"):
            body.append(f"Rollback: {_compact_text(experiment['rollback'])}")
        if experiment.get("manual_recovery"):
            body.append(f"Manual recovery steps: {_compact_text(experiment['manual_recovery'])}")
        if experiment.get("interface_attention"):
            body.append(f"Interface needs attention: {_compact_text(experiment['interface_attention'])}")
        self._pending_candidate = None
        self._approval_menu = None
        self.menu = PauseMenu(
            prompt="Suggested fix result",
            body=body,
            options=[BACK_TO_MENU_OPTION, EXIT_RESULT_OPTION],
            selected=0,
            footer=["Up/Down or number keys: Choose", "Enter: Select", "Esc: Back"],
            allow_back=True,
        )
        self.mode = "menu"

    def execute_pending_repair(self) -> None:
        if self.mode != "repair_pending":
            return
        candidate = self._pending_candidate or {}
        try:
            result = self.repair_runner(candidate)
        except Exception as exc:
            result = {"status": "ERROR", "error": str(exc)}
        if not isinstance(result, dict):
            result = {"status": "ERROR", "error": "repair runner returned no result"}
        self._show_repair_result(result)

    def _show_revert_result(self, result: dict) -> None:
        status = str(result.get("status", "UNKNOWN"))
        changed = bool(result.get("changed_configuration"))
        if status == "NO_CHANGES":
            prompt = "Nothing to revert"
            body = ["No changes from RTL8126 Doctor need to be reverted."]
        elif status == "ROLLED_BACK":
            prompt = "Changes reverted"
            body = [
                "Your previous settings have been restored."
                if changed
                else "Your settings were already back at their original values."
            ]
        else:
            prompt = "Could not revert all changes"
            body = [f"Status: {status}"]
            if changed:
                body.append("Some changes were already reverted before the problem occurred.")
            error = result.get("error")
            if error:
                body.append(f"Error: {error}")
            pending = result.get("pending_recovery")
            if isinstance(pending, list):
                for item in pending[:3]:
                    if not isinstance(item, dict):
                        continue
                    name = item.get("candidate_id") or item.get("experiment_id") or item.get("file")
                    detail = item.get("reason") or item.get("status") or "needs attention"
                    body.append(f"Needs attention: {name}: {_compact_text(detail)}")
            experiments = result.get("experiments")
            if isinstance(experiments, list):
                for entry in experiments:
                    if not isinstance(entry, dict):
                        continue
                    experiment = entry.get("experiment")
                    if isinstance(experiment, dict) and experiment.get("manual_recovery"):
                        body.append(
                            "Manual recovery steps: "
                            + _compact_text(experiment["manual_recovery"])
                        )
            body.append("No further changes will be made automatically.")
        self._pending_candidate = None
        self._approval_menu = None
        self.menu = PauseMenu(
            prompt=prompt,
            body=body,
            options=[BACK_TO_MENU_OPTION, EXIT_RESULT_OPTION],
            selected=0,
            footer=["Up/Down or number keys: Choose", "Enter: Select", "Esc: Back"],
            allow_back=True,
        )
        self.mode = "menu"

    def execute_pending_revert(self) -> None:
        if self.mode != "revert_pending":
            return
        try:
            result = self.revert_runner()
        except Exception as exc:
            result = {"status": "ERROR", "error": str(exc)}
        if not isinstance(result, dict):
            result = {"status": "ERROR", "error": "revert runner returned no result"}
        self._show_revert_result(result)

    # ------------------------------------------------------------------
    # Frame loop
    # ------------------------------------------------------------------
    def tick(self, dt: float, width: int | None = None, height: int | None = None) -> None:
        if width is not None and height is not None:
            self.resize(width, height)
        dt = max(0.0, float(dt))
        if self.mode == "finished" or self.mode == "opening":
            return
        if self.mode == "boot":
            self.boot_elapsed += dt
            if self.boot_elapsed >= BOOT_DURATION:
                self.mode = "loading"
            return
        self._apply_pending_game_size()
        if self.mode == "loading" and self.menu is None:
            self.game.advance(dt)
            if self.game.verification_failed and self.report is not None:
                self._show_verification_failure({"ok": False})
                return
            if self.report is not None and self.game.finalized and self._main_menu is None:
                self._main_menu = self._build_main_menu()
                self.menu = self._main_menu
                self.mode = "menu"
            return
        if self.mode == "exit":
            self.game.advance_exit(dt)
            if self.game.exit_finished:
                self.mode = "game_over"
                self.game_over_elapsed = 0.0
            return
        if self.mode == "game_over":
            self.game_over_elapsed += dt
            if self.game_over_elapsed >= GAME_OVER_HOLD:
                self.mode = "finished"
            return
        # Any menu/pending action freezes the arcade animation.

    def render(self) -> Frame:
        if self.mode == "opening":
            return render_opening_screen(
                self.opening_selected, self.width, self.height, unicode=self.unicode
            )
        if self.mode == "boot":
            return render_boot_screen(self.width, self.height, unicode=self.unicode)
        if self.menu is not None:
            return render_pause_menu(self.menu, self.width, self.height, unicode=self.unicode)
        if self.mode == "game_over":
            return render_game_over_screen(self.game, self.width, self.height, unicode=self.unicode)
        return render_game_frame(self.game, self.width, self.height, unicode=self.unicode)


# ----------------------------------------------------------------------
# Curses terminal backend and CLI entry point
# ----------------------------------------------------------------------
def terminal_supports_unicode() -> bool:
    encoding = (
        getattr(sys.stdout, "encoding", None)
        or locale.getpreferredencoding(False)
        or ""
    ).lower()
    return "utf" in encoding


def is_interactive_terminal(stdin=None, stdout=None, environ=None) -> bool:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    environ = environ if environ is not None else os.environ
    try:
        if not stdin.isatty() or not stdout.isatty():
            return False
    except Exception:
        return False
    term = str(environ.get("TERM", "")).strip().lower()
    if not term or term == "dumb":
        return False
    return curses is not None


def _plain_interactive_report(root: DoctorRoot, redactor: Redactor,
                              include_sensitive: bool) -> int:
    report = collect_diagnostic_report(
        root, redactor, include_sensitive, run_verification=False
    )
    rendered = render_human(report)
    if not include_sensitive:
        rendered = redactor.text(rendered)
    sys.stdout.write(rendered)
    return 0


class CursesTerminal:
    def __init__(self):
        self.screen = None
        self.color_enabled = False

    def open(self) -> None:
        if curses is None:
            raise RuntimeError("curses is unavailable")
        os.environ.setdefault("ESCDELAY", "25")
        try:
            locale.setlocale(locale.LC_ALL, "")
        except locale.Error:
            pass
        self.screen = curses.initscr()
        try:
            curses.noecho()
            curses.cbreak()
            self.screen.keypad(True)
            try:
                curses.curs_set(0)
            except curses.error:
                pass
            self.screen.timeout(33)
            self.color_enabled = bool(
                curses.has_colors() and not os.environ.get("NO_COLOR")
            )
            if self.color_enabled:
                curses.start_color()
                try:
                    curses.use_default_colors()
                except curses.error:
                    pass
                try:
                    curses.init_pair(1, curses.COLOR_WHITE, curses.COLOR_BLACK)
                    curses.init_pair(2, curses.COLOR_GREEN, curses.COLOR_BLACK)
                    curses.init_pair(3, curses.COLOR_RED, curses.COLOR_BLACK)
                    curses.init_pair(4, curses.COLOR_WHITE, curses.COLOR_RED)
                except curses.error:
                    self.color_enabled = False
                else:
                    try:
                        self.screen.bkgd(" ", curses.color_pair(1))
                    except curses.error:
                        pass
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self.screen is None:
            return
        try:
            try:
                self.screen.keypad(False)
            except Exception:
                pass
            try:
                self.screen.timeout(-1)
            except Exception:
                pass
            try:
                curses.nocbreak()
            except Exception:
                pass
            try:
                curses.echo()
            except Exception:
                pass
            try:
                curses.curs_set(1)
            except Exception:
                pass
        finally:
            try:
                curses.endwin()
            finally:
                self.screen = None

    def size(self) -> tuple[int, int]:
        if self.screen is None:
            return (0, 0)
        height, width = self.screen.getmaxyx()
        return (width, height)

    def _attribute(self, style: str):
        if not self.color_enabled:
            return 0
        if style == STYLE_GREEN:
            return curses.color_pair(2)
        if style == STYLE_RED:
            return curses.color_pair(3)
        if style == STYLE_RED_BG:
            return curses.color_pair(4)
        # Background cells also use the white-on-black pair so the arcade
        # screen keeps a black background instead of the terminal default.
        return curses.color_pair(1)

    def draw(self, frame: Frame) -> None:
        if self.screen is None:
            return
        height, width = self.screen.getmaxyx()
        self.screen.erase()
        for y in range(min(height, len(frame.lines))):
            line = frame.lines[y][:width]
            styles = frame.styles[y][:width]
            x = 0
            while x < len(line):
                style = styles[x]
                end = x + 1
                while end < len(line) and styles[end] == style:
                    end += 1
                text = line[x:end]
                try:
                    self.screen.addstr(y, x, text, self._attribute(style))
                except curses.error:
                    pass
                x = end
        try:
            self.screen.noutrefresh()
            curses.doupdate()
        except curses.error:
            pass

    def key(self):
        if self.screen is None:
            return -1
        try:
            return self.screen.getch()
        except curses.error:
            return -1


def normalize_key_code(code) -> str | None:
    if curses is None:
        return None
    if code in (curses.KEY_UP, ord("k")):
        return "up"
    if code in (curses.KEY_DOWN, ord("j")):
        return "down"
    if code == curses.KEY_PPAGE:
        return "pageup"
    if code == curses.KEY_NPAGE:
        return "pagedown"
    if code in (10, 13, curses.KEY_ENTER):
        return "enter"
    if code in (27,):
        return "escape"
    if ord("1") <= code <= ord("9"):
        return chr(code)
    return None


def _run_curses_ui(root: DoctorRoot, redactor: Redactor,
                   include_sensitive: bool) -> int | None:
    terminal = CursesTerminal()
    try:
        terminal.open()
    except Exception:
        return None
    events: queue.Queue = queue.Queue()

    def progress_callback(event) -> None:
        events.put(("progress", event))

    def worker() -> None:
        try:
            report = collect_diagnostic_report(
                root,
                redactor,
                include_sensitive,
                progress_callback=progress_callback,
                run_verification=False,
            )
            events.put(("done", report))
        except BaseException as exc:  # pragma: no cover - defensive UI boundary
            events.put(("error", exc))
            return
        try:
            verification = verify_diagnostic_report(
                report, progress_callback=progress_callback
            )
        except BaseException as exc:  # pragma: no cover - defensive UI boundary
            verification = {
                "ok": False,
                "total": VERIFICATION_CHECK_COUNT,
                "passed": 0,
                "checks": [],
                "failures": [f"report verification raised {type(exc).__name__}: {exc}"],
            }
        events.put(("verification_done", verification))

    stop_signal = {"number": None}
    old_handlers = {}

    def handle_stop_signal(signum, _frame):
        stop_signal["number"] = signum

    try:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, signal.SIGHUP):
                try:
                    old_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, handle_stop_signal)
                except (ValueError, OSError):
                    pass
        width, height = terminal.size()
        app = InteractiveApp(
            width=width,
            height=height,
            unicode=terminal_supports_unicode(),
            include_sensitive=include_sensitive,
        )
        worker_started = False
        last_tick = time.monotonic()
        while app.mode != "finished":
            if stop_signal["number"] is not None:
                app.interrupt(128 + int(stop_signal["number"]))
                break
            now = time.monotonic()
            dt = max(0.0, min(0.12, now - last_tick))
            last_tick = now
            width, height = terminal.size()
            while True:
                try:
                    kind, payload = events.get_nowait()
                except queue.Empty:
                    break
                if kind == "progress":
                    app.record_progress(payload)
                elif kind == "done":
                    app.diagnostic_finished(payload)
                elif kind == "verification_done":
                    app.verification_finished(payload)
                elif kind == "error":
                    app.diagnostic_failed(payload)
            app.tick(dt, width, height)
            if app.mode == "loading" and not worker_started:
                worker_started = True
                threading.Thread(
                    target=worker, name="rtl8126-diagnose", daemon=True
                ).start()
            if app.mode in ("plan_pending", "repair_pending", "revert_pending"):
                terminal.draw(app.render())
                if app.mode == "plan_pending":
                    app.execute_pending_plan()
                elif app.mode == "repair_pending":
                    app.execute_pending_repair()
                else:
                    app.execute_pending_revert()
                last_tick = time.monotonic()
                continue
            terminal.draw(app.render())
            if app.mode == "finished":
                break
            code = terminal.key()
            if code == -1:
                continue
            if curses is not None and code == curses.KEY_RESIZE:
                continue
            key = normalize_key_code(code)
            if key is not None:
                app.handle_key(key)
        return app.exit_code
    except KeyboardInterrupt:
        try:
            app.interrupt(130)
        except Exception:
            pass
        return 130
    except Exception:  # pragma: no cover - last-resort cleanup
        return 1
    finally:
        for sig, handler in old_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        terminal.close()


def run_interactive_cli(args) -> int:
    root = DoctorRoot()
    redactor = Redactor(root, include_sensitive=args.include_sensitive)
    if not is_interactive_terminal():
        return _plain_interactive_report(root, redactor, args.include_sensitive)
    result = _run_curses_ui(root, redactor, args.include_sensitive)
    if result is None:
        return _plain_interactive_report(root, redactor, args.include_sensitive)
    return result
