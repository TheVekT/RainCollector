"""Human-like mouse trajectory generation using minimum-jerk + quadratic Bezier curves."""
from enum import Enum
import math
import random
import time
from typing import List, Tuple

import numpy as np
import pyautogui

pyautogui.FAILSAFE = False


class Speed(Enum):
    SLOW = "slow"
    MEDIUM = "medium"
    FAST = "fast"


def _minimum_jerk_scale(s: float) -> float:
    """Minimum-jerk polynomial time-scaling for s in [0, 1]."""
    return 10 * s**3 - 15 * s**4 + 6 * s**5


def _bezier_quad(p0: np.ndarray, p1: np.ndarray, p2: np.ndarray, t: float) -> np.ndarray:
    """Evaluate a quadratic Bezier curve with one midpoint control point."""
    return (1 - t) ** 2 * p0 + 2 * (1 - t) * t * p1 + t**2 * p2


def human_moveTo(
    x: int,
    y: int,
    *,
    speed: Speed = Speed.MEDIUM,
    jitter_range: Tuple[int, int] = (0, 0),
    samples_per_sec: int = 250,
    target_tolerance: float = 10.0,
    fitts_W: float = 12.0,
    hold_button: bool = False,
    interpolate: bool = True,
    debug: bool = False,
) -> None:
    """
    Move the cursor toward (x, y) along a minimum-jerk curved path with motor noise.

    Args:
        x, y: Target screen coordinates in pixels.
        speed: Movement speed profile (Speed.SLOW, Speed.MEDIUM, Speed.FAST).
        jitter_range: (max_x_px, max_y_px) uniform final target offset.
        samples_per_sec: Sampling rate for trajectory generation.
        target_tolerance: Distance threshold (px) triggering micro-corrections.
        fitts_W: Target width parameter (px) for Fitts' law movement time.
        hold_button: Hold left mouse button during trajectory (for dragging).
        interpolate: Add intermediate points when hold_button is enabled.
        debug: Print trajectory diagnostics if True.
    """
    sx, sy = pyautogui.position()
    start = np.array([sx, sy], dtype=float)
    end = np.array([x, y], dtype=float)

    if hold_button:
        pyautogui.mouseDown(button="left")
        if debug:
            print("Left mouse button held down")
        time.sleep(round(random.uniform(0.04, 0.07), 2))

    jx = random.uniform(-abs(jitter_range[0]), abs(jitter_range[0]))
    jy = random.uniform(-abs(jitter_range[1]), abs(jitter_range[1]))
    end = end + np.array([jx, jy], dtype=float)

    screen_w, screen_h = pyautogui.size()
    end[0] = max(0, min(screen_w - 1, end[0]))
    end[1] = max(0, min(screen_h - 1, end[1]))

    distance = float(np.linalg.norm(end - start))
    if distance < 1.0:
        if debug:
            print("Already at target (or within 1px).")
        pyautogui.moveTo(int(end[0]), int(end[1]))
        return

    speed_params = {
        Speed.SLOW: (0.08, 0.25),
        Speed.MEDIUM: (0.05, 0.18),
        Speed.FAST: (0.03, 0.12),
    }
    a, b = speed_params[speed]
    mt = a + b * math.log2(distance / max(1.0, fitts_W) + 1.0)
    mt_jitter_factor = {"slow": 0.25, "medium": 0.15, "fast": 0.12}[speed.value]
    mt = max(0.015, mt * random.uniform(1.0 - mt_jitter_factor, 1.0 + mt_jitter_factor))

    if debug:
        print(f"Distance: {distance:.1f}px, MT: {mt:.3f}s, jitter: ({jx:.1f}, {jy:.1f})")

    mid = (start + end) / 2.0
    vec = end - start
    perp = np.array([-vec[1], vec[0]])
    norm = np.linalg.norm(perp)
    if norm > 0:
        perp = perp / norm
    max_curve = distance * random.uniform(-0.12, 0.12)
    control = mid + perp * max_curve

    n_samples = max(3, min(int(samples_per_sec * mt), 30))
    if hold_button:
        n_samples = max(6, min(int(samples_per_sec * mt * 2), 60))
    dt = mt / n_samples

    speed_noise_k = {"slow": 0.3, "medium": 0.5, "fast": 0.8}[speed.value]
    noise_scale_base = 0.0012

    points: List[np.ndarray] = []
    for i in range(n_samples + 1):
        t_raw = i / n_samples
        s = _minimum_jerk_scale(t_raw)
        points.append(_bezier_quad(start, control, end, s))

    noisy_points: List[np.ndarray] = []
    for i, pt in enumerate(points):
        if i == 0:
            v_local = np.linalg.norm(points[i + 1] - points[i]) / max(1e-6, dt)
        else:
            v_local = np.linalg.norm(points[i] - points[i - 1]) / max(1e-6, dt)
        sigma = noise_scale_base * v_local * speed_noise_k
        noise = np.random.normal(loc=0.0, scale=sigma, size=2)
        noisy_points.append(pt + noise)

    if interpolate and hold_button and len(noisy_points) > 1:
        interpolated_points = []
        for i in range(len(noisy_points) - 1):
            p1 = noisy_points[i]
            p2 = noisy_points[i + 1]
            interpolated_points.append(p1)
            seg_dist = np.linalg.norm(p2 - p1)
            if seg_dist > 1.0:
                n_interp = int(seg_dist)
                steps = min(n_interp, 3)
                for j in range(1, steps):
                    interpolated_points.append(p1 + (j / steps) * (p2 - p1))
        interpolated_points.append(noisy_points[-1])
        noisy_points = interpolated_points

    start_time = time.perf_counter()
    prev_tx, prev_ty = int(round(noisy_points[0][0])), int(round(noisy_points[0][1]))

    for idx, pt in enumerate(noisy_points):
        tx = max(0, min(screen_w - 1, int(round(pt[0]))))
        ty = max(0, min(screen_h - 1, int(round(pt[1]))))

        try:
            if hold_button:
                dx = tx - prev_tx
                dy = ty - prev_ty
                if dx != 0 or dy != 0:
                    pyautogui.drag(dx, dy, duration=0, _pause=False)
                prev_tx, prev_ty = tx, ty
            else:
                pyautogui.moveTo(tx, ty, _pause=False)
        except pyautogui.FailSafeException:
            if debug:
                print("FailSafe triggered — aborting human_moveTo.")
            if hold_button:
                pyautogui.mouseUp(button="left")
            return

        sleep_time = dt * 0.3 if (interpolate and hold_button) else dt
        if idx < len(noisy_points) - 1:
            target_time = start_time + (idx + 1) * sleep_time
            sleep_for = target_time - time.perf_counter()
            if sleep_for > 0:
                time.sleep(sleep_for)

    final_pos = np.array(pyautogui.position(), dtype=float)
    dist_left = float(np.linalg.norm(end - final_pos))
    if debug:
        print(f"After main move: dist_left = {dist_left:.2f}px")

    correction_attempts = 0
    while dist_left > target_tolerance and correction_attempts < 2:
        corr_mt = max(0.01, 0.04 * (dist_left / max(1.0, fitts_W)))
        corr_samples = max(2, int(samples_per_sec * corr_mt * 0.5))
        corr_end = end + np.array([random.uniform(-0.8, 0.8), random.uniform(-0.8, 0.8)])

        corr_points = []
        cursor_pos = final_pos
        for i in range(corr_samples + 1):
            s = _minimum_jerk_scale(i / corr_samples)
            pt = (1 - s) * cursor_pos + s * corr_end
            v_local = np.linalg.norm(pt - cursor_pos) / max(1e-6, corr_mt / corr_samples)
            sigma = noise_scale_base * v_local * (0.5 * speed_noise_k)
            corr_points.append(pt + np.random.normal(scale=sigma, size=2))
            cursor_pos = pt

        corr_dt = corr_mt / max(1, corr_samples)
        for p in corr_points:
            tx = max(0, min(screen_w - 1, int(round(p[0]))))
            ty = max(0, min(screen_h - 1, int(round(p[1]))))
            try:
                pyautogui.moveTo(tx, ty, _pause=False)
            except pyautogui.FailSafeException:
                if debug:
                    print("FailSafe triggered during correction — aborting.")
                return
            time.sleep(corr_dt)

        final_pos = np.array(pyautogui.position(), dtype=float)
        dist_left = float(np.linalg.norm(end - final_pos))
        correction_attempts += 1
        if debug:
            print(f"Correction {correction_attempts}: dist_left = {dist_left:.2f}px")

    try:
        pyautogui.moveTo(int(round(end[0])), int(round(end[1])), _pause=False)
    except pyautogui.FailSafeException:
        if debug:
            print("FailSafe triggered on final snap.")

    if hold_button:
        time.sleep(round(random.uniform(0.04, 0.07), 2))
        pyautogui.mouseUp(button="left")
        if debug:
            print("Left mouse button released")
