#!/bin/bash
# Old timers may still fire after an upgrade. Only retire their legacy password.
exec /usr/local/sbin/filmkorn-otp migrate
