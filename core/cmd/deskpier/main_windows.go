// DeskPier is the standalone Windows gateway. No interpreter or helper daemon.
package main

import (
	"flag"
	"fmt"
	"os"
	"os/signal"
	"path/filepath"

	"deskpier.local/core/internal/native"
	"golang.org/x/sys/windows"
)

func notify(msg string) {
	windows.MessageBox(0, windows.StringToUTF16Ptr(msg), windows.StringToUTF16Ptr("DeskPier · Go 原生版"), windows.MB_OK|windows.MB_ICONWARNING)
}
func open(url string) {
	if windows.ShellExecute(0, windows.StringToUTF16Ptr("open"), windows.StringToUTF16Ptr(url), nil, nil, 1) != nil {
		notify("无法打开浏览器。请检查系统默认浏览器后重新打开面板。")
	}
}
func main() {
	exe, e := os.Executable()
	if e != nil {
		os.Exit(1)
	}
	home := filepath.Dir(exe)
	o := native.Options{Forbidden: []string{home}}
	flag.StringVar(&o.Dir, "data", filepath.Join(home, ".deskpier-native"), "private data directory")
	flag.IntVar(&o.PanelPort, "panel-port", 18777, "management port, 0 for ephemeral")
	flag.IntVar(&o.LocalPort, "local-port", 18776, "private MCP port")
	flag.IntVar(&o.EdgePort, "edge-port", 18778, "fixed-address MCP port")
	protect := flag.String("protect", "", "optional protected installation directory")
	quiet := flag.Bool("headless", false, "no tray, browser or message boxes")
	stop := flag.Bool("stop", false, "stop the instance in this data directory")
	panel := flag.Bool("open", false, "only open the existing instance")
	settings := flag.Bool("settings", false, "open connection settings without starting forwarding")
	flag.Parse()
	if flag.NArg() > 0 {
		os.Exit(2)
	}
	fail := func(err error) {
		if *quiet {
			fmt.Fprintln(os.Stderr, err)
		} else {
			notify(err.Error())
		}
		os.Exit(1)
	}
	if *protect != "" {
		o.Forbidden = append(o.Forbidden, *protect)
	}
	if *stop {
		if _, e := native.Control(o.Dir, "shutdown"); e != nil {
			fail(e)
		}
		return
	}
	openPanel := func(link string) {
		if *settings {
			link += "/settings"
		}
		open(link)
	}
	if !*quiet || *panel {
		if u, e := native.Control(o.Dir, "ticket"); e == nil {
			openPanel(u)
			return
		} else if *panel {
			fail(e)
		}
	}
	a, e := native.Start(o)
	if e != nil {
		fail(e)
	}
	defer a.Close()
	interrupts := make(chan os.Signal, 1)
	signal.Notify(interrupts, os.Interrupt)
	defer signal.Stop(interrupts)
	if !*quiet {
		go tray(a)
		openPanel(a.OpenURL())
	}
	select {
	case <-a.Done():
	case <-interrupts:
	}
}
