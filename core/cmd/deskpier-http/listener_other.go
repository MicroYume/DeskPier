//go:build !windows

package main

import (
	"errors"
	"net"
)

func sharedListener([]byte) (net.Listener, error) {
	return nil, errors.New("socket transfer requires Windows")
}
