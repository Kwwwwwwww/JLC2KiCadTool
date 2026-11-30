# 为 KiCad 等外部命令采集进程 CPU 时间和内存用量。
"""Process-only native timing and memory evidence, without modifying its workload."""
from datetime import datetime,timezone
import os,time,threading


# 按平台初始化采集器，记录指标或采集不可用的原因。
class ProcessMetrics:
    def __init__(self, pid):
        self.pid=pid;self.started=time.monotonic();self.started_utc=datetime.now(timezone.utc).isoformat()
        self.samples=[];self.stop_event=threading.Event();self.handle=None;self.error=None
        if os.name=='nt':
            import ctypes
            from ctypes import wintypes as w
            self.ctypes=ctypes;self.w=w
            self.kernel=ctypes.WinDLL('kernel32',use_last_error=True)
            self.psapi=ctypes.WinDLL('psapi',use_last_error=True)
            self.kernel.OpenProcess.argtypes=[w.DWORD,w.BOOL,w.DWORD];self.kernel.OpenProcess.restype=w.HANDLE
            self.kernel.CloseHandle.argtypes=[w.HANDLE];self.kernel.CloseHandle.restype=w.BOOL
            self.kernel.GetProcessTimes.argtypes=[w.HANDLE,*([ctypes.POINTER(w.FILETIME)]*4)];self.kernel.GetProcessTimes.restype=w.BOOL
            self.kernel.GetSystemTimes.argtypes=[ctypes.POINTER(w.FILETIME)]*3;self.kernel.GetSystemTimes.restype=w.BOOL
            class Memory(ctypes.Structure):
                _fields_=[('cb',w.DWORD),('PageFaultCount',w.DWORD),
                    *[(n,ctypes.c_size_t) for n in ('PeakWorkingSetSize','WorkingSetSize','QuotaPeakPagedPoolUsage',
                      'QuotaPagedPoolUsage','QuotaPeakNonPagedPoolUsage','QuotaNonPagedPoolUsage',
                      'PagefileUsage','PeakPagefileUsage','PrivateUsage')]]
            self.Memory=Memory
            self.psapi.GetProcessMemoryInfo.argtypes=[w.HANDLE,ctypes.POINTER(Memory),w.DWORD]
            self.psapi.GetProcessMemoryInfo.restype=w.BOOL
            self.handle=self.kernel.OpenProcess(0x0400|0x0010,False,pid)
            if not self.handle:self.error=f'OpenProcess failed: {ctypes.get_last_error()}'
        else:self.error='process CPU and peak memory collector not implemented on this platform'
        self.system_start=self._system_times()
        self._sample()
        self.thread=threading.Thread(target=self._collect,daemon=True);self.thread.start()

    # 采样目标进程的 CPU 计数和峰值内存指标。
    def _sample(self):
        if not self.handle:return
        c=self.ctypes;w=self.w
        created,exited,kernel,user=[w.FILETIME() for _ in range(4)]
        row={}
        if self.kernel.GetProcessTimes(self.handle,c.byref(created),c.byref(exited),c.byref(kernel),c.byref(user)):
            ticks=lambda f:(f.dwHighDateTime<<32)|f.dwLowDateTime
            row.update(created_ticks=ticks(created),exited_ticks=ticks(exited),kernel_ticks=ticks(kernel),user_ticks=ticks(user))
        memory=self.Memory();memory.cb=c.sizeof(memory)
        if self.psapi.GetProcessMemoryInfo(self.handle,c.byref(memory),memory.cb):
            row.update(peak_working_set_bytes=memory.PeakWorkingSetSize,peak_commit_bytes=memory.PeakPagefileUsage)
        if row:self.samples.append(row)

    # 在后台间隔采样，直到外部命令结束。
    def _collect(self):
        while not self.stop_event.wait(.2):self._sample()

    def _system_times(self):
        if not self.handle:return None
        values=[self.w.FILETIME() for _ in range(3)]
        if not self.kernel.GetSystemTimes(*(self.ctypes.byref(v) for v in values)):return None
        return [((v.dwHighDateTime<<32)|v.dwLowDateTime)/1e7 for v in values]

    # 停止采样并汇总资源指标，将进程用量和同期系统负载分别记录。
    def finish(self):
        self.stop_event.set();self.thread.join();self._sample()
        result=dict(pid=self.pid,wall_seconds=time.monotonic()-self.started,observation_started_utc=self.started_utc,
                    scope='root process including all its threads; descendants are not aggregated',sample_interval_seconds=.2)
        times=[r for r in self.samples if 'user_ticks' in r]
        if times:
            last=times[-1];result.update(user_cpu_seconds=last['user_ticks']/1e7,kernel_cpu_seconds=last['kernel_ticks']/1e7,
                cpu_seconds=(last['user_ticks']+last['kernel_ticks'])/1e7,
                process_started_utc=datetime.fromtimestamp(last['created_ticks']/1e7-11644473600,timezone.utc).isoformat())
            if last['exited_ticks']:
                result['process_wall_seconds']=(last['exited_ticks']-last['created_ticks'])/1e7
        for name in ('peak_working_set_bytes','peak_commit_bytes'):
            values=[r[name] for r in self.samples if name in r]
            if values:result[name]=max(values)
        result['resource_status']='available' if times and 'peak_working_set_bytes' in result else 'unavailable'
        system_end=self._system_times()
        if self.system_start is not None and system_end is not None:
            idle,kernel,user=[b-a for a,b in zip(self.system_start,system_end)]
            observed_cpu=((times[-1]['user_ticks']+times[-1]['kernel_ticks']-times[0]['user_ticks']-times[0]['kernel_ticks'])/1e7) if times else 0
            result['system_load']=dict(logical_processors=os.cpu_count(),aggregate_busy_cpu_seconds=kernel+user-idle,
                aggregate_total_cpu_seconds=kernel+user,scope='system CPU during observation; includes unrelated processes',
                other_cpu_seconds_estimate=max(0,kernel+user-idle-observed_cpu))
        if self.error:result['resource_diagnostic']=self.error
        if self.handle:self.kernel.CloseHandle(self.handle);self.handle=None
        return result
