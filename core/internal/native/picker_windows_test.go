//go:build windows

package native

import (
	"testing"
	"unicode/utf16"
	"unsafe"

	"golang.org/x/sys/windows"
)

const (
	pickerTestFail        = uintptr(0x80004005)
	pickerTestCancel      = uintptr(0x800704c7)
	pickerTestChangedMode = uintptr(0x80010106)
)

type pickerFakeObject struct {
	vtable *uintptr
}

type pickerFake struct {
	failAt   string
	showHR   uintptr
	selected string

	dialog, item  pickerFakeObject
	name          []uint16
	events        []string
	threads       []uint32
	options       uint32
	owner         uintptr
	title         string
	display       uint32
	releases      int
	itemReleases  int
	frees         int
	uninitializes int
}

func newPickerFake() *pickerFake {
	f := &pickerFake{selected: `C:\synthetic\folder`}
	dialogMethods := make([]uintptr, 21)
	itemMethods := make([]uintptr, 6)
	f.dialog.vtable = &dialogMethods[0]
	f.item.vtable = &itemMethods[0]
	mark := func(name string) {
		f.events = append(f.events, name)
		f.threads = append(f.threads, windows.GetCurrentThreadId())
	}
	dialogMethods[2] = windows.NewCallback(func(uintptr) uintptr {
		mark("release-dialog")
		f.releases++
		return 0
	})
	dialogMethods[3] = windows.NewCallback(func(_ uintptr, owner uintptr) uintptr {
		mark("show")
		f.owner = owner
		if f.failAt == "show" {
			return pickerTestFail
		}
		return f.showHR
	})
	dialogMethods[9] = windows.NewCallback(func(_ uintptr, options uintptr) uintptr {
		mark("set-options")
		f.options = uint32(options)
		if f.failAt == "options" {
			return pickerTestFail
		}
		return 0
	})
	dialogMethods[10] = windows.NewCallback(func(_ uintptr, options *uint32) uintptr {
		mark("get-options")
		*options = 0x4
		if f.failAt == "get-options" {
			return pickerTestFail
		}
		return 0
	})
	dialogMethods[17] = windows.NewCallback(func(_ uintptr, title *uint16) uintptr {
		mark("set-title")
		f.title = windows.UTF16PtrToString(title)
		if f.failAt == "title" {
			return pickerTestFail
		}
		return 0
	})
	dialogMethods[20] = windows.NewCallback(func(_ uintptr, result *unsafe.Pointer) uintptr {
		mark("get-result")
		// Deliberately return an object even on failure to verify defensive cleanup.
		*result = unsafe.Pointer(&f.item)
		if f.failAt == "result" {
			return pickerTestFail
		}
		return 0
	})
	itemMethods[2] = windows.NewCallback(func(uintptr) uintptr {
		mark("release-item")
		f.itemReleases++
		return 0
	})
	itemMethods[5] = windows.NewCallback(func(_ uintptr, display uintptr, output **uint16) uintptr {
		mark("display-name")
		f.display = uint32(display)
		f.name = utf16.Encode([]rune(f.selected + "\x00"))
		*output = &f.name[0]
		if f.failAt == "display" {
			return pickerTestFail
		}
		return 0
	})
	return f
}

func installPickerFake(t *testing.T, f *pickerFake) {
	t.Helper()
	previous := pickerHooks
	pickerHooks = pickerSystem{
		initialize: func(options uint32) uintptr {
			f.events = append(f.events, "initialize")
			f.threads = append(f.threads, windows.GetCurrentThreadId())
			if options != windows.COINIT_APARTMENTTHREADED|windows.COINIT_DISABLE_OLE1DDE {
				t.Errorf("COM options = %#x", options)
			}
			if f.failAt == "initialize" {
				return pickerTestFail
			}
			if f.failAt == "changed-mode" {
				return pickerTestChangedMode
			}
			return 1 // S_FALSE still requires CoUninitialize.
		},
		uninitialize: func() {
			f.events = append(f.events, "uninitialize")
			f.threads = append(f.threads, windows.GetCurrentThreadId())
			f.uninitializes++
		},
		create: func(class, iface *windows.GUID, context uint32) (unsafe.Pointer, uintptr) {
			f.events = append(f.events, "create")
			f.threads = append(f.threads, windows.GetCurrentThreadId())
			wantClass := windows.GUID{Data1: 0xdc1c5a9c, Data2: 0xe88a, Data3: 0x4dde, Data4: [8]byte{0xa5, 0xa1, 0x60, 0xf8, 0x2a, 0x20, 0xae, 0xf7}}
			wantInterface := windows.GUID{Data1: 0xd57c7288, Data2: 0xd4ad, Data3: 0x4768, Data4: [8]byte{0xbe, 0x02, 0x9d, 0x96, 0x95, 0x32, 0xd9, 0x60}}
			if *class != wantClass || *iface != wantInterface || context != windows.CLSCTX_INPROC_SERVER {
				t.Error("wrong FileOpenDialog activation")
			}
			// Also exercise cleanup for a non-nil failure output.
			if f.failAt == "create" {
				return unsafe.Pointer(&f.dialog), pickerTestFail
			}
			return unsafe.Pointer(&f.dialog), 0
		},
		free: func(pointer unsafe.Pointer) {
			f.events = append(f.events, "free")
			f.threads = append(f.threads, windows.GetCurrentThreadId())
			if len(f.name) == 0 || pointer != unsafe.Pointer(&f.name[0]) {
				t.Error("freed the wrong display-name pointer")
			}
			f.frees++
		},
	}
	t.Cleanup(func() { pickerHooks = previous })
}

func (f *pickerFake) checkThread(t *testing.T) {
	t.Helper()
	if len(f.threads) == 0 {
		t.Fatal("no synthetic COM calls")
	}
	for _, id := range f.threads {
		if id == 0 || id != f.threads[0] {
			t.Fatalf("COM crossed OS threads: %v", f.threads)
		}
	}
}

func TestPickerSelectsFolderAndBalancesResources(t *testing.T) {
	f := newPickerFake()
	installPickerFake(t, f)
	path, err := pickFolder()
	if err != nil || path != f.selected {
		t.Fatalf("pickFolder = %q, %v", path, err)
	}
	const required = 0x20 | 0x40 | 0x800 | 0x8
	if f.options&required != required || f.options&0x4 == 0 {
		t.Fatalf("dialog options = %#x", f.options)
	}
	if f.owner != 0 || f.title != "选择文件夹" || f.display != 0x80058000 {
		t.Fatalf("dialog presentation/result mismatch: owner=%x title=%q display=%x", f.owner, f.title, f.display)
	}
	if f.releases != 1 || f.itemReleases != 1 || f.frees != 1 || f.uninitializes != 1 {
		t.Fatalf("unbalanced resources: dialog=%d item=%d free=%d uninitialize=%d", f.releases, f.itemReleases, f.frees, f.uninitializes)
	}
	f.checkThread(t)
}

func TestPickerCancelIsNotError(t *testing.T) {
	f := newPickerFake()
	f.showHR = pickerTestCancel
	installPickerFake(t, f)
	path, err := pickFolder()
	if path != "" || err != nil {
		t.Fatalf("cancel = %q, %v", path, err)
	}
	if f.releases != 1 || f.itemReleases != 0 || f.frees != 0 || f.uninitializes != 1 {
		t.Fatalf("cancel leaked resources: %+v", f)
	}
	for _, event := range f.events {
		if event == "get-result" || event == "display-name" {
			t.Fatalf("cancel continued to result: %v", f.events)
		}
	}
	f.checkThread(t)
}

func TestPickerFailuresAreFixedAndClean(t *testing.T) {
	for _, stage := range []string{"initialize", "changed-mode", "create", "get-options", "options", "title", "show", "result", "display", "empty"} {
		t.Run(stage, func(t *testing.T) {
			f := newPickerFake()
			if stage == "empty" {
				f.selected = ""
			} else {
				f.failAt = stage
			}
			installPickerFake(t, f)
			path, err := pickFolder()
			if path != "" || err != errPickFolder || err.Error() != "无法选择文件夹，请重试。" {
				t.Fatalf("failure = %q, %v", path, err)
			}
			if f.uninitializes > 1 || f.releases > 1 || f.itemReleases > 1 || f.frees > 1 {
				t.Fatalf("duplicate cleanup: %+v", f)
			}
			switch stage {
			case "initialize", "changed-mode":
				if f.uninitializes != 0 || f.releases != 0 {
					t.Fatalf("failed initialization cleaned up COM: %+v", f)
				}
			default:
				if f.uninitializes != 1 || f.releases != 1 {
					t.Fatalf("missing dialog cleanup: %+v", f)
				}
			}
			if stage == "result" || stage == "display" || stage == "empty" {
				if f.itemReleases != 1 {
					t.Fatalf("missing item cleanup: %+v", f)
				}
			}
			if stage == "display" || stage == "empty" {
				if f.frees != 1 {
					t.Fatalf("missing name cleanup: %+v", f)
				}
			}
			if stage != "initialize" && stage != "changed-mode" {
				f.checkThread(t)
			}
		})
	}
}

func TestPickerPanelOnlyAndCancel(t *testing.T) {
	a := boot(t, t.TempDir())
	f := newPickerFake()
	f.selected = `F:\synthetic\示例项目`
	installPickerFake(t, f)
	body := M{"action": "pick-folder", "revision": state(t, a)["revision"]}
	request(t, a.Panel+"/api/action", "not-a-session", body, 403)
	request(t, a.Edge+"/api/action", a.Key, body, 404)
	if len(f.events) != 0 {
		t.Fatal("unauthorized dialog")
	}
	a.picker.Lock()
	request(t, a.Panel+"/api/action", a.Key, body, 400)
	a.picker.Unlock()
	if len(f.events) != 0 {
		t.Fatal("duplicate dialog")
	}
	if got := do(t, a, "pick-folder", M{})["path"]; got != f.selected {
		t.Fatal("missing folder")
	}
	f.showHR = pickerTestCancel
	if got := do(t, a, "pick-folder", M{})["path"]; got != "" {
		t.Fatal("cancel leaked a path")
	}
	if len(state(t, a)["servers"].([]any)) != 1 {
		t.Fatal("picker changed services")
	}
}
