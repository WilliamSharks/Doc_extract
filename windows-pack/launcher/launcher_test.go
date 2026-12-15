package main

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net/http"
	"os"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestModuleRoot(t *testing.T) {
	exe := product + ".exe"
	for input, want := range map[string]string{
		`C:\Users\李 明\` + product + `\` + exe: `C:\Users\李 明\` + product,
		`D:\` + exe:            `D:\`,
		`\\server\共享 盘\` + exe: `\\server\共享 盘`,
		`\\?\C:\` + exe:        `\\?\C:\`,
		`\\?\UNC\server\共享 盘\` + product + `\` + exe: `\\?\UNC\server\共享 盘\` + product,
		exe: "", `C:起始位置\应用.exe`: "", `\起始位置\应用.exe`: "", `C:\资料\`: "",
	} {
		got, err := moduleRoot(input)
		if got != want || (err != nil) != (want == "") {
			t.Errorf("%q => %q, %v; want %q", input, got, err, want)
		}
	}
}

func TestBackendCommand(t *testing.T) {
	root := `C:\Users\陈 一\` + product
	cmd := backendCommand(root, []string{"pYtHoNuTf8=0", "Path=unchanged", "PythonIOEncoding=ascii"})
	if cmd.dir != root || cmd.exe != root+`\runtime\python.exe` || !reflect.DeepEqual(cmd.args, strings.Fields("-m uvicorn main:app --host 127.0.0.1 --port 8000")) || !reflect.DeepEqual(cmd.env, []string{"Path=unchanged", "PYTHONUTF8=1", "PYTHONIOENCODING=utf-8"}) {
		t.Fatalf("unexpected command: %#v", cmd)
	}
}

type transportFunc func(*http.Request) (*http.Response, error)

func (f transportFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestHealthProtocol(t *testing.T) {
	for _, tc := range []struct {
		label, body string
		code        int
		want        healthState
	}{
		{"healthy", `{"status":"healthy","module":"unified","learning_center_loaded":false}`, 200, healthy},
		{"foreign", `{"status":"healthy","module":"other"}`, 200, otherService},
		{"unready", `{"status":"starting","module":"unified"}`, 200, otherService},
		{"missing", `{"status":"healthy"}`, 200, otherService},
		{"text", "unified healthy", 200, otherService},
		{"trailing", `{"status":"healthy","module":"unified"}x`, 200, otherService},
		{"oversize", strings.Repeat(" ", 8193), 200, otherService},
		{"redirect", "", 302, otherService}, {"httpError", "", 503, otherService}, {"noConnection", "", 0, unreachable},
	} {
		t.Run(tc.label, func(t *testing.T) {
			c := directClient()
			c.Transport = transportFunc(func(r *http.Request) (*http.Response, error) {
				if r.URL.String() != "http://127.0.0.1:8000/health" {
					t.Fatalf("unexpected request %s", r.URL)
				}
				if tc.code == 0 {
					return nil, errors.New("offline")
				}
				hdr := http.Header{}
				if tc.code == 302 {
					hdr.Set("Location", "http://example.invalid/")
				}
				return &http.Response{StatusCode: tc.code, Header: hdr, Body: io.NopCloser(strings.NewReader(tc.body)), Request: r}, nil
			})
			if got := checkHealth(context.Background(), c); got != tc.want {
				t.Fatalf("got %d; want %d", got, tc.want)
			}
		})
	}
}

func TestDirectTransport(t *testing.T) {
	for _, k := range []string{"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"} {
		t.Setenv(k, "http://example.invalid")
	}
	client := directClient()
	if client.Transport.(*http.Transport).Proxy != nil || client.Timeout <= 0 || client.Timeout > time.Second {
		t.Fatal("health must go directly to loopback with a short timeout")
	}
}

func fixture(t *testing.T) launcher {
	t.Helper()
	return launcher{lock: func() (func(), error) { return func() {}, nil }, health: func(context.Context) healthState { return unreachable }, available: func() bool { return true }, start: func() (*child, error) { t.Fatal("unexpected process start"); return nil, nil }, open: func(string) error { t.Fatal("unexpected browser open"); return nil }, output: io.Discard, interval: time.Millisecond, timeout: time.Second}
}

func TestColdStartWaitsAndKeepsConsole(t *testing.T) {
	l := fixture(t)
	var checks atomic.Int32
	var started, stopped, opened bool
	var output bytes.Buffer
	l.output = &output
	done := make(chan error, 1)
	l.health = func(context.Context) healthState {
		if checks.Add(1) < 4 {
			return unreachable
		}
		return healthy
	}
	l.start = func() (*child, error) { started = true; return &child{done, func() { stopped = true }}, nil }
	l.open = func(url string) error {
		if !started || stopped || checks.Load() < 4 || url != "http://127.0.0.1:8000/" {
			t.Fatal("browser opened early or outside official homepage")
		}
		opened = true
		done <- errors.New("exit 7")
		return nil
	}
	err := l.run(context.Background())
	if err == nil || !strings.Contains(err.Error(), "exit 7") {
		t.Fatalf("unexpected exit: %v", err)
	}
	if !opened || !stopped || !strings.Contains(output.String(), "Closing this window will stop the service.") {
		t.Fatal("incomplete lifecycle")
	}
}

func TestReuse(t *testing.T) {
	l := fixture(t)
	l.health = func(context.Context) healthState { return healthy }
	opens := 0
	l.available = func() bool { t.Fatal("already healthy"); return false }
	l.open = func(url string) error {
		if url != homeURL {
			t.Fatal(url)
		}
		opens++
		return nil
	}
	if err := l.run(context.Background()); err != nil || opens != 1 {
		t.Fatalf("opens=%d, error=%v", opens, err)
	}
}

func TestBusyPort(t *testing.T) {
	for _, state := range []healthState{unreachable, otherService} {
		l := fixture(t)
		l.health = func(context.Context) healthState { return state }
		l.available = func() bool { return false }
		if err := l.run(context.Background()); err != portConflict || !strings.Contains(err.Error(), "Port 8000 is already in use") {
			t.Fatalf("unexpected %v", err)
		}
	}
}

func TestEarlyExitInterruptsBlockedProbe(t *testing.T) {
	l := fixture(t)
	l.timeout = 30 * time.Second
	done := make(chan error, 1)
	var probes atomic.Int32
	var stopped bool
	l.health = func(ctx context.Context) healthState {
		if probes.Add(1) > 1 {
			done <- errors.New("exit 42")
			<-ctx.Done()
		}
		return unreachable
	}
	l.start = func() (*child, error) { return &child{done, func() { stopped = true }}, nil }
	before := time.Now()
	err := l.run(context.Background())
	if err == nil || !strings.Contains(err.Error(), "42") || !stopped || time.Since(before) > time.Second {
		t.Fatalf("failed early-exit handling: %v", err)
	}
}

func TestTimeoutCleansUp(t *testing.T) {
	l := fixture(t)
	l.timeout = 10 * time.Millisecond
	stopped := false
	l.start = func() (*child, error) { return &child{make(chan error), func() { stopped = true }}, nil }
	if err := l.run(context.Background()); !errors.Is(err, context.DeadlineExceeded) || !stopped {
		t.Fatalf("timeout: %v", err)
	}
}

func TestConcurrentLaunchesShareOneChild(t *testing.T) {
	l := fixture(t)
	var gate sync.Mutex
	var starts, opens atomic.Int32
	var ready atomic.Bool
	started := make(chan struct{})
	secondAtLock := make(chan struct{})
	var locks atomic.Int32
	l.lock = func() (func(), error) {
		if locks.Add(1) == 2 {
			close(secondAtLock)
		}
		gate.Lock()
		return gate.Unlock, nil
	}
	l.health = func(context.Context) healthState {
		if ready.Load() {
			return healthy
		}
		return unreachable
	}
	l.start = func() (*child, error) { starts.Add(1); close(started); return &child{make(chan error), func() {}}, nil }
	l.open = func(url string) error {
		if url != homeURL || !ready.Load() {
			return errors.New("wrong homepage or not ready")
		}
		opens.Add(1)
		return nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	owner := make(chan error, 1)
	go func() { owner <- l.run(ctx) }()
	<-started
	other := make(chan error, 1)
	go func() { other <- l.run(ctx) }()
	<-secondAtLock
	ready.Store(true)
	if err := <-other; err != nil {
		t.Fatal(err)
	}
	cancel()
	if err := <-owner; err != nil {
		t.Fatal(err)
	}
	if starts.Load() != 1 || opens.Load() != 2 {
		t.Fatalf("starts %d, opens %d", starts.Load(), opens.Load())
	}
}

func TestWindowsLifecycleSource(t *testing.T) {
	data, err := os.ReadFile("windows_amd64.go")
	if err != nil {
		t.Fatal(err)
	}
	src := string(data)
	for _, term := range []string{"//go:build windows && amd64", "GetModuleFileNameW", "SetConsoleTitleW", "CreateMutexW", "CreateJobObjectW", "SetInformationJobObject", "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE", "PROC_THREAD_ATTRIBUTE_JOB_LIST", "syscall.CreateProcess(", "syscall.CREATE_UNICODE_ENVIRONMENT", "SetConsoleCtrlHandler", "syscall.ExitProcess(0)", "syscall.CloseHandle(job)", "ShellExecuteExW", "Press Enter to close this window."} {
		if !strings.Contains(src, term) {
			t.Errorf("missing %q", term)
		}
	}
	for _, term := range []string{"GetShortPathName", "os.Getwd(", "os.Chdir(", "windowsgui"} {
		if strings.Contains(src, term) {
			t.Errorf("unexpected %q", term)
		}
	}
}
