# Illustrator Local Agent native bridge

The Windows x64 build uses the official Illustrator 30.x C++ SDK. Obtain the SDK
from [Adobe Developer Console](https://console.adobe.io/downloads/ai), accept
the Adobe Developer Terms for the download, and follow the SDK's terms for
building and distributing plugins. The project contains original bridge source.
The SDK and the generated PiPL resource come from your local build environment.
See [Adobe's PiPL instructions](https://blog.developer.adobe.com/en/publish/2021/01/an-illustrator-25-1-update-for-plugin-developers).

## Build and install

Use an x64 MSVC environment with CMake 3.24 or later. Set the PiPL interpreter
to the one required by the SDK's local generator if its default Python 3
lookup needs an override.

~~~powershell
cmake -S native_plugin -B native_plugin/build -A x64 -DILLUSTRATOR_SDK_ROOT=C:/sdk/illustrator-30
cmake --build native_plugin/build --config Release
ctest --test-dir native_plugin/build -C Release --output-on-failure
~~~

The SDK-independent C++ protocol test is also available with
`-DILLUSTRATOR_BUILD_AIP=OFF`. It exercises the binary command decoder on
its own C++20 toolchain.

Close Illustrator before installing. Obtain the expected SHA-256 from the
locally reviewed build artifact and pass it explicitly.

~~~powershell
.\native_plugin\scripts\install_aip.ps1 -AipPath C:\build\IllustratorLocalAgent.aip -ExpectedSha256 <hash> -PluginDirectory C:\IllustratorDevPlugins
.\native_plugin\scripts\install_aip.ps1 -RollbackFile <receipt.RollbackFile> -ExpectedSha256 <receipt.RollbackSha256> -PluginDirectory C:\IllustratorDevPlugins
~~~

The installer verifies the incoming and staged bytes and replaces any existing
bridge under the approved filename atomically. The receipt names the original
backup and its hash. Add `-WhatIf` to check the source and target paths without
installing. For a development folder, choose it as an additional plugin folder
in Illustrator preferences and restart the application.

## Capability evidence

A default build exposes capability discovery and inspection of exactly one
selected artwork object. `ai_native_bridge_status` reports the Illustrator.exe
file version, the SDK family, pointer width, acquired suite versions, evidence
ID and supported commands. Configure `ILLUSTRATOR_NATIVE_PROFILE` with the
absolute path of the approved profile JSON. Use the returned `profile` fields
after checking them against the deployed build and its host acceptance results.
The client requires an exact profile match before using Tier 1.

Enable a command in an operator-reviewed build with the exact
`ILLUSTRATOR_VERIFIED_HOST` file version, the acceptance record's
`ILLUSTRATOR_EVIDENCE_ID` and `ILLUSTRATOR_VERIFIED_COMMANDS` as a
semicolon-separated CMake list. Validate individual commands on disposable
documents. Confirm paint order and stroke width after save and reopen,
round-trip effects supplied by third parties with and without the originating
plugin, and confirm the expected artwork after Outline Stroke. Keep that
evidence with the build and profile. The contract fixture and mock Illustrator
scripts exercise the integration and carry no Illustrator host acceptance.

An unavailable pipe, an ABI mismatch or an unadvertised command selects the
caller's compatibility operation. A timed-out command that might have reached
Illustrator and an explicitly reported SEH fault latch `host_state_suspect`.
The Python session and the native plugin stop accepting further writes after a
suspect outcome. Inspect the private draft and the host state before restarting
the affected session. For the production ZIP pipeline, retain and reconcile any
batch whose WAL reports an unknown host response.

## Protocol

The endpoint is `\\.\pipe\IllustratorLocalAgent.v1.<Windows session ID>`.
The server requires the logon SID, rejects remote clients, and uses a single
pipe instance. The client checks the pipe server's terminal session and the
configured Illustrator executable before sending a request. See
[Windows named-pipe access control](https://learn.microsoft.com/en-us/windows/win32/ipc/named-pipe-security-and-access-rights).

The little-endian frame begins with a 32-bit body length, with an 8–16,384 byte
body. The body starts with `AILB`, one protocol version byte, one command byte and
a 16-bit status. Request status is zero. Successful replies carry the fixed
payload for the command. The client acknowledges a received reply with byte
`0x06`. This lets the server disconnect without a blocking flush.

| Command | Request payload | Result |
| --- | --- | --- |
| `ping_capabilities` | Empty | SDK family, pointer width, three suite versions, command bitmask, PID, host version and evidence ID |
| `inspect_art_style` | Empty | An inspection ID and the selected object's ordered paint stack |
| `edit_art_style_layers` | Inspection ID, layer index, width in points | Verified stroke width and updated stack |
| `reorder_art_style` | Inspection ID, source index, final index | Verified updated stack |
| `preserve_unknown_effects` | Inspection ID | Equality result and before/after effect inventories |
| `dispatch_action_id` | Inspection ID and registered action byte | Acknowledged Outline Stroke result |

Inspection IDs are 64-bit nonces tied to the active document, selection, art
style and modification timestamp. They expire after 30 seconds, and a mutation
consumes its nonce. Requests that miss the UI callback deadline while queued
return busy and do not enter the SDK. The Illustrator timer callback acquires
App Context before executing a command. Style editing composes a detached
native parser and checks its equivalence before assignment. The parser keeps
the SDK-owned effect dictionaries throughout the edit.

The deployable plugin must be built and loaded against the official SDK in
the intended Illustrator build. The current project verification surface covers
the Python client, a real local Windows pipe with a fixture server, C++ source
constraints, and the compatibility path.
