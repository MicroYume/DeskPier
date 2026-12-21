package main

import (
	"runtime"
	"unsafe"

	"deskpier.local/core/internal/native"
	"golang.org/x/sys/windows"
)

// The hidden window, popup menu and message loop share one OS thread.
// Closing the app via HTTP, the tray or Ctrl+C follows the same cleanup path.
type winClass struct {
	style                    uint32
	proc                     uintptr
	clsExtra, winExtra       int32
	instance                 windows.Handle
	icon, cursor, background uintptr
	menu, name               *uint16
}
type point struct{ X, Y int32 }
type message struct {
	hwnd    uintptr
	msg     uint32
	w, l    uintptr
	time    uint32
	pt      point
	private uint32
}
type notifyData struct {
	size                uint32
	hwnd                uintptr
	id, flags, callback uint32
	icon                uintptr
	tip                 [128]uint16
	state, mask         uint32
	info                [256]uint16
	version             uint32
	title               [64]uint16
	infoFlags           uint32
	guid                windows.GUID
	balloon             uintptr
}

func tray(a *native.App) {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	user := windows.NewLazySystemDLL("user32.dll")
	call := func(n string, args ...uintptr) uintptr { r, _, _ := user.NewProc(n).Call(args...); return r }
	shell := windows.NewLazySystemDLL("shell32.dll").NewProc("Shell_NotifyIconW")
	const event = 0x8001
	var data notifyData
	data.size = uint32(unsafe.Sizeof(data))
	data.id = 1
	data.flags = 7
	data.callback = event
	copy(data.tip[:], windows.StringToUTF16("DeskPier v"+native.Version))
	icon := func(op uintptr) { shell.Call(op, uintptr(unsafe.Pointer(&data))) }
	taskbar, _, _ := user.NewProc("RegisterWindowMessageW").Call(uintptr(unsafe.Pointer(windows.StringToUTF16Ptr("TaskbarCreated"))))
	var instance windows.Handle
	if windows.GetModuleHandleEx(2, nil, &instance) != nil {
		return
	}
	data.icon = call("LoadIconW", uintptr(instance), 1)
	if data.icon == 0 { // Developer builds can omit the release icon.
		data.icon = call("LoadIconW", 0, 32512)
	}
	wc := winClass{style: 8, instance: instance, name: windows.StringToUTF16Ptr("DeskPierNativeTray")}
	wc.proc = windows.NewCallback(func(hwnd, msg, w, l uintptr) uintptr {
		switch msg {
		case event:
			if l == 0x203 {
				go open(a.OpenURL())
			}
			if l == 0x205 {
				menu := call("CreatePopupMenu")
				if menu == 0 {
					return 0
				}
				defer call("DestroyMenu", menu)
				for i, label := range []string{"打开管理面板", "紧急停止所有服务", "退出 DeskPier 原生版"} {
					user.NewProc("AppendMenuW").Call(menu, 0, uintptr(i+1), uintptr(unsafe.Pointer(windows.StringToUTF16Ptr(label))))
				}
				var p point
				user.NewProc("GetCursorPos").Call(uintptr(unsafe.Pointer(&p)))
				call("SetForegroundWindow", hwnd)
				switch call("TrackPopupMenu", menu, 0x102, uintptr(p.X), uintptr(p.Y), 0, hwnd, 0) {
				case 1:
					go open(a.OpenURL())
				case 2:
					go a.Emergency()
				case 3:
					go a.Close()
				}
				call("PostMessageW", hwnd, 0, 0, 0)
			}
			return 0
		case 0x10:
			call("DestroyWindow", hwnd)
			return 0
		case 2:
			icon(2)
			call("PostQuitMessage", 0)
			return 0
		case taskbar:
			if taskbar != 0 {
				icon(0)
				return 0
			}
		}
		return call("DefWindowProcW", hwnd, msg, w, l)
	})
	if rc, _, _ := user.NewProc("RegisterClassW").Call(uintptr(unsafe.Pointer(&wc))); rc == 0 {
		return
	}
	defer func() { user.NewProc("UnregisterClassW").Call(uintptr(unsafe.Pointer(wc.name)), uintptr(instance)) }()
	data.hwnd, _, _ = user.NewProc("CreateWindowExW").Call(0, uintptr(unsafe.Pointer(wc.name)), uintptr(unsafe.Pointer(windows.StringToUTF16Ptr("DeskPier"))), 0, 0, 0, 0, 0, 0, 0, uintptr(instance), 0)
	if data.hwnd == 0 {
		return
	}
	icon(0)
	go func() { <-a.Done(); call("PostMessageW", data.hwnd, 0x10, 0, 0) }()
	var msg message
	get, translate, dispatch := user.NewProc("GetMessageW"), user.NewProc("TranslateMessage"), user.NewProc("DispatchMessageW")
	for {
		n, _, _ := get.Call(uintptr(unsafe.Pointer(&msg)), 0, 0, 0)
		if int32(n) <= 0 {
			break
		}
		translate.Call(uintptr(unsafe.Pointer(&msg)))
		dispatch.Call(uintptr(unsafe.Pointer(&msg)))
	}
}
