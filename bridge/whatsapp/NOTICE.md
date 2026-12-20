# WhatsApp bridge distribution

The combined executable is distributed under GNU GPL version 3, without
warranty. Aether's own adapter source retains its MIT license in LICENSE.
The executable links libsignal (GPLv3) and unmodified Whatsmeow and
go.mau.fi/util (MPL 2.0). Those MPL files remain available under MPL 2.0.
Keep the executable with this notice and whatsapp-source.zip. The archive
includes the adapter, build hook, module locks, vendor/modules.txt, compiled
dependency sources and their original notices. See vendor/go.mau.fi/libsignal/LICENSE
for the GPL and vendor/go.mau.fi/whatsmeow/LICENSE for the MPL.
GO-LICENSE covers the Go runtime. The standard toolchain and runtime source
are available from https://go.dev/dl/ under go1.27.5.src.tar.gz.

To rebuild offline, extract the archive, install Go 1.27.5 for the target
host and run the following in the extracted directory with CGO_ENABLED=0,
GOWORK=off and GOTOOLCHAIN=local. Append .exe to the output name on Windows.

```sh
go build -mod=vendor -buildvcs=false -trimpath -ldflags="-s -w" -o whatsapp-bridge .
```

Replace the binary beside transport.py while Aether is stopped. Keep its
execute permission. Installation does not enable live account access.
