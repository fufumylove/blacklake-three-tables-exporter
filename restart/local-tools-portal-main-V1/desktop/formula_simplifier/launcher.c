#define UNICODE
#define _UNICODE
#define WINVER 0x0601
#define _WIN32_WINNT 0x0601
#include <windows.h>
#include <commdlg.h>
#include <setupapi.h>

#define TITLE L"公式简略版"

static WCHAR root[MAX_PATH];
DWORD _tls_index;
static DWORD extract_error;

static unsigned int length(const WCHAR *s) { unsigned int n = 0; while (s[n]) n++; return n; }
static void copy(WCHAR *dest, const WCHAR *src) { while ((*dest++ = *src++)) {} }
static void append(WCHAR *dest, const WCHAR *src) { copy(dest + length(dest), src); }
static void zero(void *p, unsigned int n) { unsigned char *b = p; while (n--) *b++ = 0; }

static BOOL make_parents(WCHAR *path) {
    unsigned int i;
    for (i = length(root) + 1; path[i]; ++i) {
        if (path[i] == L'/' || path[i] == L'\\') {
            WCHAR saved = path[i]; path[i] = 0;
            if (!CreateDirectoryW(path, NULL) && GetLastError() != ERROR_ALREADY_EXISTS) {
                path[i] = saved; return FALSE;
            }
            path[i] = L'\\';
        }
    }
    return TRUE;
}

static UINT CALLBACK extract_callback(PVOID context, UINT notification, UINT_PTR p1, UINT_PTR p2) {
    (void)context; (void)p2;
    if (notification == SPFILENOTIFY_FILEINCABINET) {
        FILE_IN_CABINET_INFO_W *info = (FILE_IN_CABINET_INFO_W *)p1;
        if (length(root) + length(info->NameInCabinet) + 2 >= MAX_PATH) {
            extract_error = ERROR_FILENAME_EXCED_RANGE; return FILEOP_ABORT;
        }
        copy(info->FullTargetName, root); append(info->FullTargetName, L"\\"); append(info->FullTargetName, info->NameInCabinet);
        if (!make_parents(info->FullTargetName)) { extract_error = GetLastError(); return FILEOP_ABORT; }
        return FILEOP_DOIT;
    }
    if (notification == SPFILENOTIFY_FILEEXTRACTED) {
        FILEPATHS_W *paths = (FILEPATHS_W *)p1;
        if (paths->Win32Error) { extract_error = paths->Win32Error; return paths->Win32Error; }
        return NO_ERROR;
    }
    if (notification == SPFILENOTIFY_NEEDNEWCABINET) return ERROR_CANCELLED;
    return NO_ERROR;
}

static void clean_directory(const WCHAR *directory) {
    WIN32_FIND_DATAW entry;
    WCHAR pattern[MAX_PATH], child[MAX_PATH];
    HANDLE search;
    copy(pattern, directory); append(pattern, L"\\*");
    search = FindFirstFileW(pattern, &entry);
    if (search != INVALID_HANDLE_VALUE) {
        do {
            if (entry.cFileName[0] == L'.' && (!entry.cFileName[1] || (entry.cFileName[1] == L'.' && !entry.cFileName[2]))) continue;
            if (length(directory) + length(entry.cFileName) + 2 >= MAX_PATH) continue;
            copy(child, directory); append(child, L"\\"); append(child, entry.cFileName);
            if (entry.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) {
                if (!(entry.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT)) clean_directory(child);
                RemoveDirectoryW(child);
            } else DeleteFileW(child);
        } while (FindNextFileW(search, &entry));
        FindClose(search);
    }
    RemoveDirectoryW(directory);
}

static BOOL choose_input(WCHAR *path) {
    static const WCHAR filter[] = L"Excel 文件 (*.xltx;*.xlsx)\0*.xltx;*.xlsx\0所有文件 (*.*)\0*.*\0\0";
    OPENFILENAMEW dialog;
    zero(&dialog, sizeof(dialog)); path[0] = 0;
    dialog.lStructSize = sizeof(dialog); dialog.hwndOwner = NULL; dialog.lpstrFilter = filter;
    dialog.lpstrFile = path; dialog.nMaxFile = MAX_PATH; dialog.lpstrTitle = L"选择需要简化的报价公式文件";
    dialog.Flags = OFN_FILEMUSTEXIST | OFN_PATHMUSTEXIST | OFN_HIDEREADONLY;
    return GetOpenFileNameW(&dialog);
}

static void default_output(const WCHAR *source, WCHAR *output) {
    unsigned int i, dot = 0;
    copy(output, source);
    for (i = 0; output[i]; ++i) {
        if (output[i] == L'\\' || output[i] == L'/') dot = 0;
        else if (output[i] == L'.') dot = i;
    }
    if (dot) output[dot] = 0;
    append(output, L"-新.xlsx");
}

static BOOL choose_output(const WCHAR *source, WCHAR *path) {
    static const WCHAR filter[] = L"Excel 工作簿 (*.xlsx)\0*.xlsx\0\0";
    OPENFILENAMEW dialog;
    zero(&dialog, sizeof(dialog)); default_output(source, path);
    dialog.lStructSize = sizeof(dialog); dialog.hwndOwner = NULL; dialog.lpstrFilter = filter;
    dialog.lpstrFile = path; dialog.nMaxFile = MAX_PATH; dialog.lpstrTitle = L"保存新文件";
    dialog.lpstrDefExt = L"xlsx"; dialog.Flags = OFN_OVERWRITEPROMPT | OFN_PATHMUSTEXIST;
    return GetSaveFileNameW(&dialog);
}

static BOOL read_status(const WCHAR *path, WCHAR *message, DWORD capacity) {
    HANDLE file = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    DWORD bytes = 0, limit;
    if (file == INVALID_HANDLE_VALUE) return FALSE;
    limit = (capacity - 1) * sizeof(WCHAR);
    if (!ReadFile(file, message, limit, &bytes, NULL)) { CloseHandle(file); return FALSE; }
    CloseHandle(file); message[bytes / sizeof(WCHAR)] = 0; return TRUE;
}

void WinMainCRTStartup(void) {
    static WCHAR input[MAX_PATH], output[MAX_PATH], temporary[MAX_PATH], cabinet[MAX_PATH];
    static WCHAR python[MAX_PATH], status[MAX_PATH], command[MAX_PATH * 4], message[2048];
    HMODULE module; HRSRC resource; HGLOBAL loaded; HANDLE file;
    DWORD size, written, code = 1; STARTUPINFOW startup; PROCESS_INFORMATION process;

    if (!choose_input(input)) ExitProcess(0);
    if (!choose_output(input, output)) ExitProcess(0);

    module = GetModuleHandleW(NULL); resource = FindResourceW(module, MAKEINTRESOURCEW(101), RT_RCDATA);
    if (!resource) goto failed;
    size = SizeofResource(module, resource); loaded = LoadResource(module, resource);
    if (!loaded || !size) goto failed;
    { DWORD n = GetTempPathW(MAX_PATH, temporary); if (!n || n > MAX_PATH - 90) goto failed; }
    if (!GetTempFileNameW(temporary, L"AFS", 0, root)) goto failed;
    DeleteFileW(root); if (!CreateDirectoryW(root, NULL)) { root[0] = 0; goto failed; }
    copy(cabinet, root); append(cabinet, L"\\payload.cab");
    file = CreateFileW(cabinet, GENERIC_WRITE, 0, NULL, CREATE_NEW, FILE_ATTRIBUTE_NORMAL, NULL);
    if (file == INVALID_HANDLE_VALUE) goto failed;
    if (!WriteFile(file, LockResource(loaded), size, &written, NULL) || written != size) { CloseHandle(file); goto failed; }
    CloseHandle(file);
    if (!SetupIterateCabinetW(cabinet, 0, extract_callback, NULL) || extract_error) goto failed;
    DeleteFileW(cabinet);

    copy(python, root); append(python, L"\\python.exe");
    copy(status, root); append(status, L"\\status.txt");
    copy(command, L"\""); append(command, python); append(command, L"\" -E -s -B worker.py \"");
    append(command, input); append(command, L"\" \""); append(command, output); append(command, L"\" \"");
    append(command, status); append(command, L"\"");
    zero(&startup, sizeof(startup)); zero(&process, sizeof(process)); startup.cb = sizeof(startup);
    if (!CreateProcessW(python, command, NULL, NULL, FALSE, CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT, NULL, root, &startup, &process)) goto failed;
    CloseHandle(process.hThread); WaitForSingleObject(process.hProcess, INFINITE);
    GetExitCodeProcess(process.hProcess, &code); CloseHandle(process.hProcess);
    if (!read_status(status, message, 2048)) copy(message, code ? L"处理失败，未能读取错误信息。" : L"处理完成。");
    MessageBoxW(NULL, message, TITLE, MB_OK | (code ? MB_ICONERROR : MB_ICONINFORMATION));
    clean_directory(root); ExitProcess(code);

failed:
    MessageBoxW(NULL, L"程序无法准备本地处理环境，请检查临时文件夹空间和写入权限。", TITLE, MB_OK | MB_ICONERROR);
    if (root[0]) clean_directory(root);
    ExitProcess(1);
}
