//go:build windows

package native

import (
	"errors"
	"runtime"
	"syscall"
	"unsafe"

	"golang.org/x/sys/windows"
)

const (
	pickerPickFolders     = 0x20
	pickerForceFileSystem = 0x40
	pickerNoChangeDir     = 0x8
	pickerPathMustExist   = 0x800
	pickerFileSystemPath  = 0x80058000 // SIGDN_FILESYSPATH
	pickerCancel          = 0x800704c7 // HRESULT_FROM_WIN32(ERROR_CANCELLED)
	pickerFailure         = 0x80004005 // E_FAIL
)

var errPickFolder = errors.New("无法选择文件夹，请重试。")

var pickerClass = windows.GUID{
	Data1: 0xdc1c5a9c, Data2: 0xe88a, Data3: 0x4dde,
	Data4: [8]byte{0xa5, 0xa1, 0x60, 0xf8, 0x2a, 0x20, 0xae, 0xf7},
}
var pickerInterface = windows.GUID{
	Data1: 0xd57c7288, Data2: 0xd4ad, Data3: 0x4768,
	Data4: [8]byte{0xbe, 0x02, 0x9d, 0x96, 0x95, 0x32, 0xd9, 0x60},
}

var pickerOLE32 = windows.NewLazySystemDLL("ole32.dll")
var (
	pickerInitializeProc   = pickerOLE32.NewProc("CoInitializeEx")
	pickerUninitializeProc = pickerOLE32.NewProc("CoUninitialize")
	pickerCreateProc       = pickerOLE32.NewProc("CoCreateInstance")
	pickerFreeProc         = pickerOLE32.NewProc("CoTaskMemFree")
)

type pickerSystem struct {
	initialize   func(options uint32) uintptr
	uninitialize func()
	create       func(class, iface *windows.GUID, context uint32) (unsafe.Pointer, uintptr)
	free         func(unsafe.Pointer)
}

var pickerHooks = pickerSystem{
	initialize: func(options uint32) uintptr {
		hr, _, _ := pickerInitializeProc.Call(0, uintptr(options))
		return hr
	},
	uninitialize: func() { pickerUninitializeProc.Call() },
	create: func(class, iface *windows.GUID, context uint32) (unsafe.Pointer, uintptr) {
		var object unsafe.Pointer
		hr, _, _ := pickerCreateProc.Call(
			uintptr(unsafe.Pointer(class)), 0, uintptr(context),
			uintptr(unsafe.Pointer(iface)), uintptr(unsafe.Pointer(&object)),
		)
		return object, hr
	},
	free: func(pointer unsafe.Pointer) { pickerFreeProc.Call(uintptr(pointer)) },
}

type pickerObject struct {
	vtable *uintptr
}

func pickerSucceeded(hr uintptr) bool { return int32(uint32(hr)) >= 0 }

// pickerCall invokes a COM method with its interface pointer as the first
// argument. Indices include the three IUnknown methods at the vtable start.
//
//go:uintptrescapes
func pickerCall(instance unsafe.Pointer, method uintptr, args ...uintptr) uintptr {
	if instance == nil {
		return pickerFailure
	}
	object := (*pickerObject)(instance)
	if object.vtable == nil {
		return pickerFailure
	}
	entry := *(*uintptr)(unsafe.Add(unsafe.Pointer(object.vtable), method*unsafe.Sizeof(uintptr(0))))
	if entry == 0 {
		return pickerFailure
	}
	arguments := make([]uintptr, 0, len(args)+1)
	arguments = append(arguments, uintptr(instance))
	arguments = append(arguments, args...)
	hr, _, _ := syscall.SyscallN(entry, arguments...)
	return hr
}

// pickFolderSTA must run on one COM apartment thread. It deliberately supplies
// no initial path. A zero owner creates an independent top-level shell window,
// rather than attaching the picker to a hidden tray window.
func pickFolderSTA(system pickerSystem) (string, error) {
	hr := system.initialize(windows.COINIT_APARTMENTTHREADED | windows.COINIT_DISABLE_OLE1DDE)
	if !pickerSucceeded(hr) {
		return "", errPickFolder
	}
	defer system.uninitialize()

	dialog, hr := system.create(&pickerClass, &pickerInterface, windows.CLSCTX_INPROC_SERVER)
	if dialog != nil {
		defer pickerCall(dialog, 2) // IUnknown::Release
	}
	if !pickerSucceeded(hr) || dialog == nil {
		return "", errPickFolder
	}

	var options uint32
	if hr = pickerCall(dialog, 10, uintptr(unsafe.Pointer(&options))); !pickerSucceeded(hr) {
		return "", errPickFolder
	}
	options |= pickerPickFolders | pickerForceFileSystem | pickerNoChangeDir | pickerPathMustExist
	if hr = pickerCall(dialog, 9, uintptr(options)); !pickerSucceeded(hr) {
		return "", errPickFolder
	}
	title, err := windows.UTF16PtrFromString("选择文件夹")
	if err != nil {
		return "", errPickFolder
	}
	if hr = pickerCall(dialog, 17, uintptr(unsafe.Pointer(title))); !pickerSucceeded(hr) {
		return "", errPickFolder
	}

	hr = pickerCall(dialog, 3, 0) // IModalWindow::Show
	if uint32(hr) == pickerCancel {
		return "", nil
	}
	if !pickerSucceeded(hr) {
		return "", errPickFolder
	}

	var item unsafe.Pointer
	hr = pickerCall(dialog, 20, uintptr(unsafe.Pointer(&item))) // IFileDialog::GetResult
	if item != nil {
		defer pickerCall(item, 2) // IShellItem::Release
	}
	if !pickerSucceeded(hr) || item == nil {
		return "", errPickFolder
	}
	var display *uint16
	hr = pickerCall(item, 5, pickerFileSystemPath, uintptr(unsafe.Pointer(&display)))
	if display != nil {
		defer system.free(unsafe.Pointer(display))
	}
	if !pickerSucceeded(hr) || display == nil {
		return "", errPickFolder
	}
	path := windows.UTF16PtrToString(display)
	if path == "" {
		return "", errPickFolder
	}
	return path, nil
}

func pickFolder() (string, error) {
	type answer struct {
		path string
		err  error
	}
	done := make(chan answer, 1)
	go func() {
		// A fresh locked thread avoids inheriting an HTTP/tray caller's COM model.
		// IFileOpenDialog::Show runs the modal message processing on this STA.
		runtime.LockOSThread()
		defer runtime.UnlockOSThread()
		path, err := pickFolderSTA(pickerHooks)
		done <- answer{path, err}
	}()
	result := <-done
	return result.path, result.err
}
