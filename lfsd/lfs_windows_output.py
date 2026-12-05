"""
Relay the desired steering, throttle and brake values to a VJoy device. 
The script receives packets tee values for pt1 fitlers for the values.
"""
import socket
import struct
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from itertools import count
from typing import cast

import pyvjoy


def linearly_interpolate(
    to_map: float, start1: float, stop1: float, start2: float, stop2: float
) -> float:
    """
    Linearly maps a values `ns` with range `[start1-stop1]` to the range `[start2-stop2]`

    Args:
        to_map (float): The value to be mapped
        start1 (float): The start of the original space
        stop1 (float): The end of the original space
        start2 (float): The start of the new space
        stop2 (float): The end of the new space

    Returns:
        float: The mapped value
    """
    return (to_map - start1) / (stop1 - start1) * (stop2 - start2) + start2


JOYSTICK_SOCKET = 30002


TYPE_PACKET = tuple[
    float,  # steering
    float,  # throttle
    float,  # brake
    float,  # clutch
    int,  # gear_delta
    float,  # time_send
    float,  # tee_steering
    float,  # tee_throttle
    float,  # tee_brake
    float,  # desired_velocity
    float,  # kp
    float,  # ki
    float,  # kd
    float,  # current velocity
]


def decode_packet(packet: bytes) -> TYPE_PACKET:
    """
    Decodes a packet containing steering, throttle and brake information

    Args:
        packet: The packet to decode

    Returns:
        The steering, throttle brake, clutch percentages as floats and the gear change as int
    """
    fmt = "4fid8f"
    values = cast(TYPE_PACKET, struct.unpack(fmt, packet))

    return values


def map_to_axis(val: float, min_val: float, max_val: float) -> int:
    """
    Maps a value so that it matches the range of a VJoy axis

    Args:
        val (float): The value to map
        min_val (float): The min value
        max_val (float): The max value

    Returns:
        int: The mapped VJoy value
    """
    return int(linearly_interpolate(val, min_val, max_val, 0, 0x8000))


def linearly_combine_values_over_time(
    tee: float, delta_time: float, previous_value: float, new_value: float
) -> float:
    """
    Linear combination of two values over time
    (see https://de.wikipedia.org/wiki/PT1-Glied)
    Args:
        tee (float): The parameter selecting how much we keep from the previous value
        and how much we update from the new
        delta_time (float): The time difference between the previous and new value
        previous_value (Numeric): The previous value
        new_value (Numeric): The next value

    Returns:
        The combined value
    """

    tee_over_delta_time = tee / delta_time
    tee_over_delta_time_plus_1 = tee_over_delta_time + 1
    tee_star = 1 / tee_over_delta_time_plus_1

    value_diff = new_value - previous_value

    combined_value = tee_star * value_diff + previous_value
    return combined_value


@dataclass
class PID:
    kp: float
    ki: float
    kd: float
    min_value: float | None = None
    max_value: float | None = None
    setpoint: float = field(default=0.0)
    time_of_last_calculation: float | None = field(default=None, init=False)
    integral: float = field(default=0.0, init=False)
    previous_error: float = field(default=0.0, init=False)

    def calculate(self, sensor_value: float) -> float:
        """
        Calculate the PID value
        """
        current_time = time.time()

        if self.time_of_last_calculation is None:
            self.time_of_last_calculation = current_time
            return 0.0

        delta_time = current_time - self.time_of_last_calculation

        if delta_time == 0:
            return 0.0

        self.time_of_last_calculation = current_time

        error = self.setpoint - sensor_value

        self.integral += error * delta_time
        derivative = (error - self.previous_error) / delta_time

        self.previous_error = error

        pid_value = self.kp * error + self.ki * self.integral + self.kd * derivative

        if self.min_value is not None:
            pid_value = max(pid_value, self.min_value)

        if self.max_value is not None:
            pid_value = min(pid_value, self.max_value)

        return pid_value


def default_values() -> TYPE_PACKET:
    """
    Returns the default values for the packet
    """
    return (
        0.0,
        0.0,
        0.5,
        0.0,
        0,
        0.0,
        0.0,
        0.0,
        0.0,
        -1 * float("inf"),
        0.0,
        0.0,
        0.0,
        0.0,
    )


def main() -> None:
    """
    The main loop, connects to VJoy and waits for incoming packets, when they come they are executed as soon as possible
    """
    # raise an error if there are more than 2 arguments
    if len(sys.argv) > 2:
        raise ValueError("Too many arguments, at most 1 is allowed")

    # if there is 1 argument then it is the port
    if len(sys.argv) == 2:
        joystick_socket = int(sys.argv[1])
        assert 0 < joystick_socket < 65535, "The port must be between 0 and 65535"
    else:
        joystick_socket = JOYSTICK_SOCKET

    delays: deque[float] = deque(maxlen=100)

    pid = PID(0.0, 0.0, 0.0, -1, 1)

    try:
        j = pyvjoy.VJoyDevice(1)

        receive_time = time.time()

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(("0.0.0.0", joystick_socket))

            timeout_secs = 0.01
            sock.settimeout(timeout_secs)

            current_steering, current_throttle, current_brake = [None] * 3
            (
                steering,
                throttle,
                brake,
                clutch,
                gear_delta,
                time_send,
                tee_steering,
                tee_throttle,
                tee_brake,
                pid.setpoint,
                pid.kp,
                pid.ki,
                pid.kd,
                current_velocity,
            ) = default_values()

            n_consecutive_timeouts = 0

            for _ in count():
                # Receive data.
                # print("Waiting for data")
                try:
                    data = sock.recv(1024)
                except socket.timeout:
                    n_consecutive_timeouts += 1

                    if n_consecutive_timeouts > 100:
                        # reset values on timeout

                        pid = PID(0.0, 0.0, 0.0, -1, 1)

                        (
                            steering,
                            throttle,
                            brake,
                            clutch,
                            gear_delta,
                            time_send,
                            tee_steering,
                            tee_throttle,
                            tee_brake,
                            pid.setpoint,
                            pid.kp,
                            pid.ki,
                            pid.kd,
                            current_velocity,
                        ) = default_values()
                else:
                    if not data:
                        break

                    n_consecutive_timeouts = 0

                    (
                        steering,
                        throttle,
                        brake,
                        clutch,
                        gear_delta,
                        time_send,
                        tee_steering,
                        tee_throttle,
                        tee_brake,
                        pid.setpoint,
                        pid.kp,
                        pid.ki,
                        pid.kd,
                        current_velocity,
                    ) = decode_packet(data)

                # print(f"Steering: {steering}, Throttle: {throttle}, Brake: {brake}, Clutch: {clutch}, Gear delta: {gear_delta}, Time send: {time_send}, Tee steering: {tee_steering}, Tee throttle: {tee_throttle}, Tee brake: {tee_brake}, Desired velocity: {desired_velocity}, Kp: {pid.kp}, Ki: {pid.ki}, Kd: {pid.kd}, Setpoint: {pid.setpoint}")

                # Calculate the PID value
                if pid.setpoint != -1 * float("inf"):
                    pid_value = pid.calculate(current_velocity)
                    throttle_brake = pid_value
                    throttle = max(throttle_brake, 0)
                    brake = max(-throttle_brake, 0)

                prev_receive_time, new_receive_time = receive_time, time.time()

                delta_receive_time = new_receive_time - prev_receive_time
                # print(f"Delta receive time: {delta_receive_time * 1000:.1f}ms")
                receive_time = new_receive_time

                delta_receive_time = max(delta_receive_time, 0.002)

                current_steering = (
                    linearly_combine_values_over_time(
                        tee_steering, delta_receive_time, current_steering, steering
                    )
                    if current_steering is not None
                    else steering
                )

                current_throttle = (
                    linearly_combine_values_over_time(
                        tee_throttle, delta_receive_time, current_throttle, throttle
                    )
                    if current_throttle is not None
                    else throttle
                )

                current_brake = (
                    linearly_combine_values_over_time(
                        tee_brake, delta_receive_time, current_brake, brake
                    )
                    if current_brake is not None
                    else brake
                )

                diff = receive_time - time_send

                delays.append(diff)

                mean_diff = sum(delays) / len(delays)
                mean_diff_ms = mean_diff * 1000
                # print(f"Mean delay: {mean_diff_ms:.1f}ms")

                steering_axis_val = map_to_axis(current_steering, -1, 1)
                throttle_axis_val = map_to_axis(current_throttle, 0, 1)
                brake_axis_val = map_to_axis(current_brake, 0, 1)
                clutch_axis_val = map_to_axis(clutch, 0, 1)

                j.set_axis(pyvjoy.HID_USAGE_X, steering_axis_val)
                j.set_axis(pyvjoy.HID_USAGE_Y, throttle_axis_val)
                j.set_axis(pyvjoy.HID_USAGE_Z, brake_axis_val)
                j.set_axis(pyvjoy.HID_USAGE_RX, clutch_axis_val)

                shift_up_button = 2
                shift_down_button = 1
                j.set_button(shift_up_button, gear_delta > 0)
                j.set_button(shift_down_button, gear_delta < 0)

    finally:
        j.reset()


if __name__ == "__main__":
    main()
