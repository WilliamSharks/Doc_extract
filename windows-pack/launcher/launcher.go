package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"strings"
	"time"
)

const (
	product        = "Smart Document Extraction"
	address        = "127.0.0.1:8000"
	homeURL        = "http://" + address + "/"
	healthURL      = homeURL + "health"
	startupTimeout = 2 * time.Minute
)

var portConflict = errors.New("Port 8000 is already in use. Close the program using it and try again.")

// GetModuleFileNameW returns a fully qualified path. Keep its drive, UNC share
// and optional extended-length prefix intact, even when the exe is at the root.
func moduleRoot(filename string) (string, error) {
	name := strings.ReplaceAll(filename, "/", `\`)
	volumePath := strings.TrimPrefix(name, `\\?\`)
	driveRoot := len(volumePath) >= 3 && volumePath[1:3] == `:\` &&
		((volumePath[0] >= 'A' && volumePath[0] <= 'Z') || (volumePath[0] >= 'a' && volumePath[0] <= 'z'))
	base := strings.LastIndex(name, `\`)
	if driveRoot && base >= 0 && base < len(name)-1 {
		if name[base-1] == ':' {
			return name[:base+1], nil
		}
		return name[:base], nil
	}
	unc := strings.TrimPrefix(name, `\\`)
	if strings.HasPrefix(name, `\\?\UNC\`) {
		unc = name[len(`\\?\UNC\`):]
	}
	parts := strings.Split(unc, `\`)
	if strings.HasPrefix(name, `\\`) && len(parts) >= 3 && parts[0] != "" && parts[0] != "?" && parts[0] != "." && parts[1] != "" && parts[len(parts)-1] != "" {
		return name[:base], nil
	}
	return "", errors.New("Could not determine the launcher's full Windows path.")
}

type command struct {
	dir, exe  string
	args, env []string
}

func backendCommand(root string, inherited []string) command {
	env := make([]string, 0, len(inherited)+2)
	for _, entry := range inherited {
		key, _, _ := strings.Cut(entry, "=")
		if !strings.EqualFold(key, "PYTHONUTF8") && !strings.EqualFold(key, "PYTHONIOENCODING") {
			env = append(env, entry)
		}
	}
	return command{dir: root, exe: strings.TrimSuffix(root, `\`) + `\runtime\python.exe`,
		args: []string{"-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", "8000"},
		env:  append(env, "PYTHONUTF8=1", "PYTHONIOENCODING=utf-8")}
}

func directClient() *http.Client {
	return &http.Client{Transport: &http.Transport{Proxy: nil, DisableKeepAlives: true}, Timeout: 800 * time.Millisecond,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
}

type healthState int

const (
	unreachable healthState = iota
	otherService
	healthy
)

func checkHealth(ctx context.Context, client *http.Client) healthState {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, healthURL, nil)
	if err != nil {
		return unreachable
	}
	resp, err := client.Do(req)
	if err != nil {
		return unreachable
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return otherService
	}
	const limit = 8192
	body, err := io.ReadAll(io.LimitReader(resp.Body, limit+1))
	var info struct {
		Module string
		Status string
	}
	if err == nil && len(body) <= limit && json.Unmarshal(body, &info) == nil && info.Module == "unified" && info.Status == "healthy" {
		return healthy
	}
	return otherService
}

// A temporary bind also detects a reserved port or a listener that accepts TCP
// but never returns a valid HTTP response. Production alone touches the socket.
func portAvailable() bool {
	listener, err := net.Listen("tcp4", address)
	if err != nil {
		return false
	}
	return listener.Close() == nil
}

type child struct {
	done <-chan error
	stop func()
}

type launcher struct {
	lock              func() (func(), error)
	health            func(context.Context) healthState
	available         func() bool
	start             func() (*child, error)
	open              func(string) error
	output            io.Writer
	interval, timeout time.Duration
}

func exited(err error) error {
	if err == nil {
		err = errors.New("exit code 0")
	}
	return fmt.Errorf("The service stopped (%w). Check the Python output above for details.", err)
}

func (l launcher) awaitReady(ctx context.Context, p *child) error {
	ctx, cancel := context.WithTimeout(ctx, l.timeout)
	defer cancel()
	ready := make(chan struct{})
	go func() {
		ticker := time.NewTicker(l.interval)
		defer ticker.Stop()
		for {
			if l.health(ctx) == healthy {
				close(ready)
				return
			}
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
			}
		}
	}()
	select {
	case err := <-p.done:
		return exited(err)
	case <-ctx.Done():
		return fmt.Errorf("Service startup timed out or was canceled (%w). Check the Python output above for details.", ctx.Err())
	case <-ready:
		select {
		case err := <-p.done:
			return exited(err)
		default:
			return nil
		}
	}
}

// Serialize the port decision through readiness so simultaneous double-clicks
// cannot start competing copies during the first interpreter's cold start.
func (l launcher) prepare(ctx context.Context) (*child, error) {
	release, err := l.lock()
	if err != nil {
		return nil, err
	}
	defer release()
	state := l.health(ctx)
	if state == healthy {
		return nil, nil
	}
	if state == otherService || !l.available() {
		return nil, portConflict
	}
	p, err := l.start()
	if err != nil {
		return nil, err
	}
	if err = l.awaitReady(ctx, p); err != nil {
		p.stop()
		return nil, err
	}
	return p, nil
}

func (l launcher) run(ctx context.Context) error {
	p, err := l.prepare(ctx)
	if err != nil {
		return err
	}
	if p == nil {
		if err = l.open(homeURL); err != nil {
			return fmt.Errorf("The service is already running. Open %s in your browser (%w).", homeURL, err)
		}
		return nil
	}
	defer p.stop()
	fmt.Fprintf(l.output, "The service is running at %s\nClosing this window will stop the service.\n", homeURL)
	if err = l.open(homeURL); err != nil {
		fmt.Fprintf(l.output, "Could not start the default browser (%v). Open %s manually.\n", err, homeURL)
	}
	select {
	case err = <-p.done:
		return exited(err)
	case <-ctx.Done():
		return nil
	}
}

func checkFiles(cmd command, mainFile string) error {
	for _, file := range []string{cmd.exe, mainFile} {
		st, err := os.Stat(file)
		if err != nil || !st.Mode().IsRegular() {
			return fmt.Errorf("The startup file %s is missing or unreadable. Extract the entire ZIP file and try again.", file)
		}
	}
	f, err := os.CreateTemp(cmd.dir, ".launcher-write-*")
	if err == nil {
		closeErr := f.Close()
		err = errors.Join(closeErr, os.Remove(f.Name()))
	}
	if err != nil {
		return fmt.Errorf("Cannot write to the program folder (%w). Move the app to a writable folder on your Desktop, in Documents, or on drive D.", err)
	}
	return nil
}
