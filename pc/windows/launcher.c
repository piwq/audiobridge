/* AudioBridge.exe: запускает python\pythonw.exe -m audiobridge.wintray из своей папки.
   Нужен, чтобы был нормальный .exe со значком для ярлыков и автозапуска. */
#include <windows.h>
#include <wchar.h>

int WINAPI wWinMain(HINSTANCE inst, HINSTANCE prev, PWSTR cmd, int show)
{
    wchar_t dir[MAX_PATH], exe[MAX_PATH + 32], line[MAX_PATH + 64], app[MAX_PATH + 8];
    GetModuleFileNameW(NULL, dir, MAX_PATH);
    wchar_t *slash = wcsrchr(dir, L'\\');
    if (slash) *slash = 0;
    swprintf(exe, MAX_PATH + 32, L"%ls\\python\\pythonw.exe", dir);
    swprintf(line, MAX_PATH + 64, L"\"%ls\" -m audiobridge.wintray", exe);
    swprintf(app, MAX_PATH + 8, L"%ls\\app", dir);

    STARTUPINFOW si = { sizeof(si) };
    PROCESS_INFORMATION pi;
    if (!CreateProcessW(exe, line, NULL, NULL, FALSE, 0, NULL, app, &si, &pi)) {
        MessageBoxW(NULL, L"Не найден python\\pythonw.exe рядом с AudioBridge.exe.\n"
                          L"Распакуй архив целиком и запускай из распакованной папки.",
                    L"AudioBridge", MB_ICONERROR);
        return 1;
    }
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    return 0;
}
