# Wolfenstein 3D for the Nano ESP32

This optional Linux build includes the regular single-thread game host,
USB keyboard and mouse input, the F11 display-update counter, and the F12
RAM-backed PNG screenshot hotkey. The archive contains executable code and
corresponding source. Provide your own compatible Wolfenstein data files.

Put the executable alongside the original data files, run `chmod +x wolf3d`,
and start it with `./wolf3d`. F12 captures are in `/tmp/wolf3d-shot-*.png`.
Copy them off the board before rebooting.

To rebuild, extract the bundled engine source into its own directory, apply
`nano-engine.patch` with `patch -p1` there, and run
`bash build.sh ENGINE_DIRECTORY OUTPUT_BINARY` from the ESP32 Linux build
container. Set `ESP32_BUILD_CACHE` if the Xtensa toolchain is in a different
location. The engine archive includes its license and third-party notices.

The release download bundles the pinned engine source (commit `88b06015aedc718f03719683abd0ee6a8965ae4a`).
