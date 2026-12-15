//go:build windows && amd64

package main

import (
	"bufio"
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

var kernel = syscall.NewLazyDLL("kernel32.dll")

func moduleName() (string, error) {
	proc := kernel.NewProc("GetModuleFileNameW")
	for size := 256; size <= 32768; size *= 2 {
		buf := make([]uint16, size)
		n, _, err := proc.Call(0, uintptr(unsafe.Pointer(&buf[0])), uintptr(size))
		if n == 0 {
			return "", fmt.Errorf("Could not read the launcher path (%w).", err)
		}
		if n < uintptr(size) {
			return syscall.UTF16ToString(buf[:n]), nil
		}
	}
	return "", fmt.Errorf("The launcher path exceeds the Windows path length limit.")
}

func console() error {
	title, _ := syscall.UTF16PtrFromString(product)
	ok, _, err := kernel.NewProc("SetConsoleTitleW").Call(uintptr(unsafe.Pointer(title)))
	if ok == 0 {
		return fmt.Errorf("Could not set the console window title (%w).", err)
	}
	kernel.NewProc("SetConsoleOutputCP").Call(65001)
	// ExitProcess closes our non-inheritable job handle even on forced teardown.
	// The child is assigned atomically by CreateProcessW, never after it runs.
	callback := syscall.NewCallback(func(event uintptr) uintptr {
		switch event {
		case 0, 1, 2, 5, 6: // CTRL_C, CTRL_BREAK, CTRL_CLOSE, CTRL_LOGOFF, CTRL_SHUTDOWN
			syscall.ExitProcess(0)
			return 1
		}
		return 0
	})
	ok, _, err = kernel.NewProc("SetConsoleCtrlHandler").Call(callback, 1)
	if ok == 0 {
		return fmt.Errorf("Could not register the console close handler (%w).", err)
	}
	return nil
}

func startupLock() (func(), error) {
	name, _ := syscall.UTF16PtrFromString(`Global\A23.Unified.Localhost.8000.Start`)
	h, _, err := kernel.NewProc("CreateMutexW").Call(0, 0, uintptr(unsafe.Pointer(name)))
	if h == 0 {
		return nil, fmt.Errorf("Could not acquire the startup lock (%w).", err)
	}
	handle := syscall.Handle(h)
	// Windows mutex ownership is tied to the OS thread, not the goroutine.
	runtime.LockOSThread()
	status, waitErr := syscall.WaitForSingleObject(handle, uint32((startupTimeout+10*time.Second)/time.Millisecond))
	if waitErr != nil || (status != 0 && status != 0x80) { // WAIT_OBJECT_0 or WAIT_ABANDONED
		syscall.CloseHandle(handle)
		runtime.UnlockOSThread()
		return nil, fmt.Errorf("The other launcher did not respond (status %d). Check its window and try again.", status)
	}
	return func() {
		kernel.NewProc("ReleaseMutex").Call(h)
		syscall.CloseHandle(handle)
		runtime.UnlockOSThread()
	}, nil
}

// These layouts match JOBOBJECT_EXTENDED_LIMIT_INFORMATION in winnt.h on amd64.
type basicLimits struct {
	perProcessTime, perJobTime     int64
	flags                          uint32
	minWorkingSet, maxWorkingSet   uintptr
	activeProcessLimit             uint32
	affinity                       uintptr
	priorityClass, schedulingClass uint32
}
type extendedLimits struct {
	basic                                                      basicLimits
	ioCounters                                                 [6]uint64
	processMemory, jobMemory, peakProcessMemory, peakJobMemory uintptr
}

func newJob() (syscall.Handle, error) {
	h, _, err := kernel.NewProc("CreateJobObjectW").Call(0, 0)
	if h == 0 {
		return 0, err
	}
	const JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
	info := extendedLimits{basic: basicLimits{flags: JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE}}
	ok, _, err := kernel.NewProc("SetInformationJobObject").Call(h, 9, uintptr(unsafe.Pointer(&info)), unsafe.Sizeof(info))
	if ok == 0 {
		syscall.CloseHandle(syscall.Handle(h))
		return 0, err
	}
	return syscall.Handle(h), nil
}

func environmentBlock(entries []string) ([]uint16, error) {
	env := append([]string(nil), entries...)
	sort.SliceStable(env, func(i, j int) bool { return strings.ToUpper(env[i]) < strings.ToUpper(env[j]) })
	var block []uint16
	for _, item := range env {
		v, err := syscall.UTF16FromString(item)
		if err != nil {
			return nil, err
		}
		block = append(block, v...)
	}
	return append(block, 0), nil
}

func createInJob(job syscall.Handle, cmd command) (syscall.ProcessInformation, error) {
	var pi syscall.ProcessInformation
	app, err := syscall.UTF16PtrFromString(cmd.exe)
	if err != nil {
		return pi, err
	}
	dir, err := syscall.UTF16PtrFromString(cmd.dir)
	if err != nil {
		return pi, err
	}
	args := []string{syscall.EscapeArg(cmd.exe)}
	for _, arg := range cmd.args {
		args = append(args, syscall.EscapeArg(arg))
	}
	line, err := syscall.UTF16PtrFromString(strings.Join(args, " "))
	if err != nil {
		return pi, err
	}
	env, err := environmentBlock(cmd.env)
	if err != nil {
		return pi, err
	}

	// Windows retains pointers inside this opaque list until it is deleted.
	initList := kernel.NewProc("InitializeProcThreadAttributeList")
	var size uintptr
	initList.Call(0, 1, 0, uintptr(unsafe.Pointer(&size)))
	if size == 0 {
		return pi, fmt.Errorf("Could not determine the size of the process attribute list.")
	}
	list := make([]uintptr, (size+unsafe.Sizeof(size)-1)/unsafe.Sizeof(size))
	var pins runtime.Pinner
	pins.Pin(&list[0])
	pins.Pin(&job)
	defer pins.Unpin()
	addr := uintptr(unsafe.Pointer(&list[0]))
	ok, _, err := initList.Call(addr, 1, 0, uintptr(unsafe.Pointer(&size)))
	if ok == 0 {
		return pi, err
	}
	defer kernel.NewProc("DeleteProcThreadAttributeList").Call(addr)
	const PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x0002000d
	ok, _, err = kernel.NewProc("UpdateProcThreadAttribute").Call(addr, 0, PROC_THREAD_ATTRIBUTE_JOB_LIST, uintptr(unsafe.Pointer(&job)), unsafe.Sizeof(job), 0, 0)
	if ok == 0 {
		return pi, err
	}
	si := struct {
		syscall.StartupInfo
		attributes uintptr
	}{attributes: addr}
	si.Cb = uint32(unsafe.Sizeof(si))
	const extendedStartupInfoPresent = 0x00080000
	// No new console, redirected stdio, inherited job handle or breakaway flag.
	// Python writes tracebacks and uvicorn diagnostics directly to this console.
	err = syscall.CreateProcess(app, line, nil, nil, false, extendedStartupInfoPresent|syscall.CREATE_UNICODE_ENVIRONMENT, &env[0], dir, &si.StartupInfo, &pi)
	return pi, err
}

func startBackend(root string) (*child, error) {
	cmd := backendCommand(root, os.Environ())
	if err := checkFiles(cmd, filepath.Join(root, "main.py")); err != nil {
		return nil, err
	}
	job, err := newJob()
	if err != nil {
		return nil, fmt.Errorf("Could not create a Windows job for the service (%w).", err)
	}
	pi, err := createInJob(job, cmd)
	if err != nil {
		syscall.CloseHandle(job)
		return nil, fmt.Errorf("Could not start the bundled Python interpreter (%w).", err)
	}
	syscall.CloseHandle(pi.Thread)
	done := make(chan error, 1)
	finished := make(chan struct{})
	go func() {
		defer close(finished)
		defer syscall.CloseHandle(pi.Process)
		_, err := syscall.WaitForSingleObject(pi.Process, syscall.INFINITE)
		var code uint32
		if err == nil {
			err = syscall.GetExitCodeProcess(pi.Process, &code)
		}
		if err == nil && code != 0 {
			err = fmt.Errorf("exit code %d", code)
		}
		done <- err
	}()
	return &child{done: done, stop: func() {
		syscall.CloseHandle(job)
		<-finished
	}}, nil
}

type shellExecuteInfo struct {
	size, mask                        uint32
	window                            uintptr
	verb, file, parameters, directory *uint16
	show                              int32
	instance, idList                  uintptr
	class                             *uint16
	classKey                          uintptr
	hotKey                            uint32
	icon, process                     uintptr
}

// Loading Shell32/User32 in the console owner changes Windows logoff delivery.
// Only this short-lived helper loads Shell32. The browser is outside the job.
func shellOpenHome() error {
	if checkHealth(context.Background(), directClient()) != healthy {
		return fmt.Errorf("The local service is not ready yet.")
	}
	buf := make([]uint16, 32768)
	n, _, err := kernel.NewProc("GetSystemDirectoryW").Call(uintptr(unsafe.Pointer(&buf[0])), uintptr(len(buf)))
	if n == 0 || n >= uintptr(len(buf)) {
		return fmt.Errorf("Could not find the Windows system folder (%w).", err)
	}
	system := syscall.UTF16ToString(buf[:n])
	shell := syscall.NewLazyDLL(filepath.Join(system, "shell32.dll"))
	ole := syscall.NewLazyDLL(filepath.Join(system, "ole32.dll"))
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	hr, _, _ := ole.NewProc("CoInitializeEx").Call(0, 6) // Apartment threaded; disable legacy OLE1 DDE.
	if int32(hr) < 0 {
		return fmt.Errorf("Could not initialize the default browser (%#x).", uint32(hr))
	}
	defer ole.NewProc("CoUninitialize").Call()
	url, _ := syscall.UTF16PtrFromString(homeURL)
	verb, _ := syscall.UTF16PtrFromString("open")
	// SEE_MASK_NOASYNC completes shell dispatch before this helper exits.
	info := shellExecuteInfo{mask: 0x100 | 0x400, verb: verb, file: url, show: 1}
	info.size = uint32(unsafe.Sizeof(info))
	rc, _, err := shell.NewProc("ShellExecuteExW").Call(uintptr(unsafe.Pointer(&info)))
	if rc == 0 {
		return fmt.Errorf("Could not start the default browser (%w).", err)
	}
	return nil
}

func launch() error {
	if err := console(); err != nil {
		return err
	}
	exe, err := moduleName()
	if err != nil {
		return err
	}
	root, err := moduleRoot(exe)
	if err != nil {
		return err
	}
	client := directClient()
	l := launcher{
		lock:      startupLock,
		health:    func(ctx context.Context) healthState { return checkHealth(ctx, client) },
		available: portAvailable,
		start:     func() (*child, error) { return startBackend(root) },
		open: func(url string) error {
			if url != homeURL {
				return fmt.Errorf("The local home page address is invalid.")
			}
			ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
			defer cancel()
			cmd := exec.CommandContext(ctx, exe, "--open-home")
			cmd.Dir = root
			cmd.SysProcAttr = &syscall.SysProcAttr{CreationFlags: 0x08000000} // CREATE_NO_WINDOW
			return cmd.Run()
		},
		output:   os.Stdout,
		interval: 250 * time.Millisecond,
		timeout:  startupTimeout,
	}
	return l.run(context.Background())
}

func main() {
	if len(os.Args) == 2 && os.Args[1] == "--open-home" {
		if err := shellOpenHome(); err != nil {
			os.Exit(1)
		}
		return
	}
	if err := launch(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		fmt.Fprintln(os.Stderr, "Press Enter to close this window.")
		bufio.NewReader(os.Stdin).ReadString('\n')
		os.Exit(1)
	}
}
