#define UNICODE
#define _UNICODE
#define WINVER 0x0501
#define _WIN32_WINNT 0x0501
#include <windows.h>
#include <setupapi.h>

#ifndef TOOL_MODE
#define TOOL_MODE L"standard"
#endif
#ifndef TOOL_TITLE
#define TOOL_TITLE L"唛头生成"
#endif

/* No C runtime linkage: imports below all exist in Windows XP. */
static WCHAR root[MAX_PATH];
DWORD _tls_index;
static DWORD extract_error;
static unsigned int length(const WCHAR *s) { unsigned int n = 0; while(s[n]) n++; return n; }
static void copy(WCHAR *dest, const WCHAR *src) { while((*dest++ = *src++)) {} }
static void append(WCHAR *dest, const WCHAR *src) { copy(dest + length(dest), src); }
static void zero(void *p, unsigned int n) { unsigned char *b = p; while(n--) *b++ = 0; }
static BOOL make_parents(WCHAR *path) {
    unsigned int i;
    for(i = length(root) + 1; path[i]; ++i) {
        if(path[i] == L'/' || path[i] == L'\\') {
            WCHAR saved = path[i]; path[i] = 0;
            if(!CreateDirectoryW(path, NULL) && GetLastError() != ERROR_ALREADY_EXISTS) { path[i] = saved; return FALSE; }
            path[i] = L'\\';
        }
    }
    return TRUE;
}
static UINT CALLBACK extract_callback(PVOID context, UINT notification, UINT_PTR p1, UINT_PTR p2) {
    (void)context; (void)p2;
    if(notification == SPFILENOTIFY_FILEINCABINET) {
        FILE_IN_CABINET_INFO_W *info = (FILE_IN_CABINET_INFO_W *)p1;
        if(length(root) + length(info->NameInCabinet) + 2 >= MAX_PATH) { extract_error = ERROR_FILENAME_EXCED_RANGE; return FILEOP_ABORT; }
        copy(info->FullTargetName, root); append(info->FullTargetName, L"\\"); append(info->FullTargetName, info->NameInCabinet);
        if(!make_parents(info->FullTargetName)) { extract_error = GetLastError(); return FILEOP_ABORT; }
        return FILEOP_DOIT;
    }
    if(notification == SPFILENOTIFY_FILEEXTRACTED) {
        FILEPATHS_W *paths = (FILEPATHS_W *)p1;
        if(paths->Win32Error) { extract_error = paths->Win32Error; return paths->Win32Error; }
        return NO_ERROR;
    }
    if(notification == SPFILENOTIFY_NEEDNEWCABINET) return ERROR_CANCELLED;
    return NO_ERROR;
}
static void clean_directory(const WCHAR *directory) {
    WIN32_FIND_DATAW entry;
    WCHAR pattern[MAX_PATH], child[MAX_PATH];
    HANDLE search;
    copy(pattern, directory); append(pattern, L"\\*");
    search = FindFirstFileW(pattern, &entry);
    if(search != INVALID_HANDLE_VALUE) {
        do {
            if(entry.cFileName[0] == L'.' && (!entry.cFileName[1] || (entry.cFileName[1] == L'.' && !entry.cFileName[2]))) continue;
            if(length(directory) + length(entry.cFileName) + 2 >= MAX_PATH) continue;
            copy(child, directory); append(child, L"\\"); append(child, entry.cFileName);
            if(entry.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) {
                if(!(entry.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT)) clean_directory(child);
                RemoveDirectoryW(child);
            } else DeleteFileW(child);
        } while(FindNextFileW(search, &entry));
        FindClose(search);
    }
    RemoveDirectoryW(directory);
}
void WinMainCRTStartup(void) {
    static WCHAR temporary[MAX_PATH], cabinet[MAX_PATH], python[MAX_PATH], command[MAX_PATH * 3], tcl[MAX_PATH], tk[MAX_PATH];
    HMODULE module = GetModuleHandleW(NULL);
    HRSRC resource = FindResourceW(module, MAKEINTRESOURCEW(101), RT_RCDATA);
    DWORD size, written, code = 1;
    HGLOBAL loaded;
    HANDLE file;
    STARTUPINFOW startup;
    PROCESS_INFORMATION process;
    if(!resource) goto failed;
    size = SizeofResource(module, resource);
    loaded = LoadResource(module, resource);
    if(!loaded || !size) goto failed;
    { DWORD n = GetTempPathW(MAX_PATH, temporary); if(!n || n > MAX_PATH - 90) goto failed; }
    if(!GetTempFileNameW(temporary, L"AMT", 0, root)) goto failed;
    DeleteFileW(root);
    if(!CreateDirectoryW(root, NULL)) { root[0] = 0; goto failed; }
    copy(cabinet, root); append(cabinet, L"\\payload.cab");
    file = CreateFileW(cabinet, GENERIC_WRITE, 0, NULL, CREATE_NEW, FILE_ATTRIBUTE_NORMAL, NULL);
    if(file == INVALID_HANDLE_VALUE) goto failed;
    if(!WriteFile(file, LockResource(loaded), size, &written, NULL) || written != size) { CloseHandle(file); goto failed; }
    CloseHandle(file);
    if(!SetupIterateCabinetW(cabinet, 0, extract_callback, NULL) || extract_error) goto failed;
    DeleteFileW(cabinet);
    copy(python, root); append(python, L"\\pythonw.exe");
    copy(tcl, root); append(tcl, L"\\tcl\\tcl8.6");
    copy(tk, root); append(tk, L"\\tcl\\tk8.6");
    SetEnvironmentVariableW(L"TCL_LIBRARY", tcl);
    SetEnvironmentVariableW(L"TK_LIBRARY", tk);
    copy(command, L"\""); append(command, python); append(command, L"\" -E -s -B desktop_ui.py "); append(command, TOOL_MODE);
    zero(&startup, sizeof(startup)); zero(&process, sizeof(process));
    startup.cb = sizeof(startup);
    if(!CreateProcessW(python, command, NULL, NULL, FALSE, CREATE_UNICODE_ENVIRONMENT, NULL, root, &startup, &process)) goto failed;
    CloseHandle(process.hThread);
    WaitForSingleObject(process.hProcess, INFINITE);
    GetExitCodeProcess(process.hProcess, &code);
    CloseHandle(process.hProcess);
    if(code) MessageBoxW(NULL, L"程序未能正常运行。请确认系统为 Windows XP SP3（64 位 XP 为 SP2）或更新版本，并重新复制完整的 EXE 文件。", TOOL_TITLE, MB_OK | MB_ICONERROR);
    clean_directory(root);
    ExitProcess(code);
failed:
    MessageBoxW(NULL, L"无法准备程序文件。请检查临时文件夹空间、目录长度及写入权限，并重新复制完整的 EXE 文件。", TOOL_TITLE, MB_OK | MB_ICONERROR);
    if(root[0]) clean_directory(root);
    ExitProcess(1);
}
