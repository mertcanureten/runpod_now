"""Proton settings for RunPod containers (loaded by Proton itself on every game start)."""

user_settings = {
    # RunPod mounts only 64-bit NVIDIA libraries; WoW64 runs 32-bit games on the 64-bit driver.
    "PROTON_USE_WOW64": "1",
    # Xalia adds a gamepad UI to launchers; without gamepads it only slows every start down.
    "PROTON_USE_XALIA": "0",
    # Xvfb has no NVIDIA GLX: run OpenGL games through Zink on the NVIDIA Vulkan driver.
    "LIBGL_KOPPER_DRI2": "1",
    "MESA_LOADER_DRIVER_OVERRIDE": "zink",
    "GALLIUM_DRIVER": "zink",
    "__GLX_VENDOR_LIBRARY_NAME": "mesa",
}
