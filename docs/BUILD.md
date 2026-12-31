# Distribution contract

The application version comes from xcstream/__init__.py. Both xcstream_main.py and the native build read it; the previous source launcher is only a compatibility entry. The release tool filenames reflect their origins, not a fixed output version.

Use CPython 3.14 and the pinned packaging/requirements-build.txt on a clean checkout matching the target OS and architecture. packaging/build.py accepts --target with linux, darwin or windows followed by -amd64 or -arm64. The Linux bundle keeps _internal; macOS and Windows use one executable plus adjacent media tools. Cross-architecture builds do not establish native launch compatibility.

XCstream.spec defines the executable. packaging/media-dependencies.json pins six downloads. packaging/release_v0910.py verifies archive members, identity, media provenance, hashes and the complete matrix. The legacy KERNEL-MEDIA-SERVER.md package filename is retained for compatibility.

Only authorized release operators should assemble redistributable packages after clearing notices and corresponding source. Tests use synthetic archives. The source workflow performs no release, upload or production signing.
