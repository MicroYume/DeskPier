package main

import (
	"errors"
	"net"
	"os"
	"unsafe"

	"golang.org/x/sys/windows"
)

// Python's socket.share supplies WSAPROTOCOL_INFOW for this specific PID.
// Duplicating the already-bound socket avoids unbind/rebind and port races.
func sharedListener(raw []byte) (net.Listener, error) {
	var info windows.WSAProtocolInfo
	size := unsafe.Sizeof(info)
	if uintptr(len(raw)) != size {
		return nil, errors.New("invalid socket info")
	}
	copy(unsafe.Slice((*byte)(unsafe.Pointer(&info)), size), raw)
	h, err := windows.WSASocket(-1, -1, -1, &info, 0, windows.WSA_FLAG_OVERLAPPED|windows.WSA_FLAG_NO_HANDLE_INHERIT)
	if err != nil {
		return nil, err
	}
	f := os.NewFile(uintptr(h), "listener")
	defer f.Close()
	return net.FileListener(f)
}
