; Voice TTS installer: the one-folder desktop build, installed for every user
; into Program Files (UAC prompt), with an all-users Start Menu entry, optional
; desktop shortcut and an entry in Settings > Apps that uninstalls it.
;
; Built by `python docs/scripts/tool-build.py --installer [--variant V]`, which passes:
;   /DVARIANT=cpu                the engine build: cpu, or nvidia (CUDA)
;   /DVERSION=0.5.0              cli.__version__
;   /DSRC=<root>\dist\VoiceTTS   the build to install
;   /DICON=<path>.ico            the app icon, drawn by icon.py
;   /DOUT=<root>\dist\VoiceTTS-cpu-0.5.0-setup.exe
;
; Each variant has its own folder, Settings > Apps entry and Start Menu name, and
; installing one removes the other: they share the window's port, the API port
; and the one-app-per-user rule, so two side by side would fight over them.
;
; The app folder is "Voice TTS", not "VoiceTTS": tool-install.py puts a source
; install (its own venv) in %LOCALAPPDATA%\Programs\VoiceTTS, and the two must
; not overwrite each other's files.
;
; This file is UTF-8 without a BOM, so tool-build.py passes /INPUTCHARSET UTF8:
; makensis otherwise reads it in the ANSI code page and mangles the Vietnamese.
;
; 0.6.0 installed per user into %LOCALAPPDATA%\Programs\Voice TTS. This one
; removes that copy first, so Settings > Apps does not list the app twice.

Unicode true
SetCompressor /SOLID lzma
SetCompressorDictSize 64

!ifndef VARIANT
  !define VARIANT "cpu"
!endif
!define UNINST_ROOT "Software\Microsoft\Windows\CurrentVersion\Uninstall"
!if "${VARIANT}" == "cpu"
  !define NAME "Voice TTS"
  !define UNINST_KEY "${UNINST_ROOT}\VoiceTTS"
  !define OTHER_KEY "${UNINST_ROOT}\VoiceTTS-NVIDIA"
!else if "${VARIANT}" == "nvidia"
  !define NAME "Voice TTS NVIDIA"
  !define UNINST_KEY "${UNINST_ROOT}\VoiceTTS-NVIDIA"
  !define OTHER_KEY "${UNINST_ROOT}\VoiceTTS"
!else
  !error "VARIANT must be cpu or nvidia, not ${VARIANT}"
!endif
; Both variants' launchers carry this name, so StopApp stops either.
!define EXE "VoiceTTS.exe"
; What a shortcut starts. The cpu build is a frozen exe; the nvidia build is its
; own Python's pythonw.exe under the app's name, running the app's sources.
!if "${VARIANT}" == "cpu"
  !define LAUNCH "$INSTDIR\${EXE}"
  !define LAUNCH_ARGS ""
!else
  !define LAUNCH "$INSTDIR\python\${EXE}"
  !define LAUNCH_ARGS '"$INSTDIR\app\cli.py" gui'
!endif

Name "${NAME}"
OutFile "${OUT}"
InstallDir "$PROGRAMFILES64\${NAME}"
InstallDirRegKey HKLM "${UNINST_KEY}" "InstallLocation"
RequestExecutionLevel admin
BrandingText "${NAME} ${VERSION}"

VIProductVersion "${VERSION}.0"
VIAddVersionKey "ProductName" "${NAME}"
VIAddVersionKey "ProductVersion" "${VERSION}"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "FileDescription" "${NAME} installer"
VIAddVersionKey "LegalCopyright" "dtbao"

!include "MUI2.nsh"
!include "FileFunc.nsh"
!include "LogicLib.nsh"

!define MUI_ICON "${ICON}"
!define MUI_UNICON "${ICON}"
!define MUI_ABORTWARNING
; MUI wraps its run parameters in double quotes, which the nvidia launch's own
; quoted path would break; a function runs it as written instead.
!define MUI_FINISHPAGE_RUN
!define MUI_FINISHPAGE_RUN_FUNCTION LaunchApp
!define MUI_FINISHPAGE_RUN_TEXT "Mở ${NAME}"

!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_COMPONENTS
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "Vietnamese"
!insertmacro MUI_LANGUAGE "English"

; The app keeps running in the tray after its window closes, and Windows will
; not replace a running exe. Closing the window only hides it, so stop it hard.
!macro StopApp
  nsExec::Exec 'taskkill /F /T /IM ${EXE}'
  Pop $0
  Sleep 500
!macroend

; Shortcuts for all users, and the 64-bit registry view: the uninstall key must
; land where Settings > Apps reads a 64-bit app from.
!macro MachineScope
  SetShellVarContext all
  SetRegView 64
!macroend

Function .onInit
  !insertmacro MachineScope
FunctionEnd

Function LaunchApp
  Exec '"${LAUNCH}" ${LAUNCH_ARGS}'
FunctionEnd

Function un.onInit
  !insertmacro MachineScope
FunctionEnd

; The 0.6.0 per-user install: run its own uninstaller in place (_?=) so this
; waits for it, then drop what an in-place uninstaller cannot delete - itself.
!macro RemovePerUserInstall
  ReadRegStr $1 HKCU "${UNINST_KEY}" "InstallLocation"
  ${If} $1 != ""
  ${AndIf} $1 != $INSTDIR
  ${AndIf} ${FileExists} "$1\uninstall.exe"
    ExecWait '"$1\uninstall.exe" /S _?=$1'
    Delete "$1\uninstall.exe"
    RMDir "$1"
  ${EndIf}
  DeleteRegKey HKCU "${UNINST_KEY}"
!macroend

; The other variant, if it is installed: its own uninstaller, in place and waited
; for, then what an in-place uninstaller cannot delete.
!macro RemoveOtherVariant
  ReadRegStr $1 HKLM "${OTHER_KEY}" "InstallLocation"
  ${If} $1 != ""
  ${AndIf} ${FileExists} "$1\uninstall.exe"
    DetailPrint "Gỡ bản Voice TTS khác trong $1"
    ExecWait '"$1\uninstall.exe" /S _?=$1'
    Delete "$1\uninstall.exe"
    RMDir "$1"
  ${EndIf}
  DeleteRegKey HKLM "${OTHER_KEY}"
!macroend

; The entry in Settings > Apps, sized as the folder is now.
!macro WriteUninstallEntry
  WriteRegStr HKLM "${UNINST_KEY}" "DisplayName" "${NAME}"
  WriteRegStr HKLM "${UNINST_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKLM "${UNINST_KEY}" "DisplayIcon" "$INSTDIR\voice-tts.ico"
  WriteRegStr HKLM "${UNINST_KEY}" "Publisher" "dtbao"
  WriteRegStr HKLM "${UNINST_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKLM "${UNINST_KEY}" "UninstallString" '"$INSTDIR\uninstall.exe"'
  WriteRegStr HKLM "${UNINST_KEY}" "QuietUninstallString" '"$INSTDIR\uninstall.exe" /S'
  WriteRegDWORD HKLM "${UNINST_KEY}" "NoModify" 1
  WriteRegDWORD HKLM "${UNINST_KEY}" "NoRepair" 1
  ${GetSize} "$INSTDIR" "/S=0K" $0 $1 $2
  WriteRegDWORD HKLM "${UNINST_KEY}" "EstimatedSize" $0
!macroend

!if "${VARIANT}" == "cpu"
Section "${NAME}" SecApp
  SectionIn RO
  !insertmacro StopApp
  !insertmacro RemovePerUserInstall
  !insertmacro RemoveOtherVariant
  ; An update must not keep files the new build dropped: they would shadow it.
  RMDir /r "$INSTDIR\_internal"
  SetOutPath "$INSTDIR"
  File /r "${SRC}\*.*"
  File "/oname=voice-tts.ico" "${ICON}"
  WriteUninstaller "$INSTDIR\uninstall.exe"

  CreateShortcut "$SMPROGRAMS\${NAME}.lnk" "${LAUNCH}" "${LAUNCH_ARGS}" "$INSTDIR\voice-tts.ico"
  !insertmacro WriteUninstallEntry
SectionEnd

!else
; The nvidia build: a Python of its own and the app's sources, with torch cu128
; and the rest fetched by pip here - ~3.3 GB, too big to carry inside.
Section "${NAME}" SecApp
  SectionIn RO
  !insertmacro StopApp
  !insertmacro RemoveOtherVariant
  ; An update replaces the Python and the app whole: a package the new
  ; requirements dropped would otherwise stay importable.
  RMDir /r "$INSTDIR\python"
  RMDir /r "$INSTDIR\app"
  SetOutPath "$INSTDIR"
  File /r "${SRC}\*.*"
  File "/oname=voice-tts.ico" "${ICON}"
  ; Written before pip runs, so a failed download still leaves a way to uninstall.
  WriteUninstaller "$INSTDIR\uninstall.exe"
  !insertmacro WriteUninstallEntry

  DetailPrint "Đang tải PyTorch CUDA và thư viện (~3.3 GB), mất vài phút..."
  ; --no-cache-dir: a 3 GB copy in the admin's pip cache would be pure waste.
  ; --log: what went wrong stays readable after a silent or failed install.
  ; --find-links: wheels built for the packages PyPI has only as source, which
  ; this Python cannot build itself (tool-build.py build_sdist_wheels).
  nsExec::ExecToLog '"$INSTDIR\python\python.exe" "$INSTDIR\python\${PIPWHL}\pip" install --no-warn-script-location --disable-pip-version-check --no-cache-dir --log "$INSTDIR\pip-install.log" --find-links "$INSTDIR\python\wheels" -r "$INSTDIR\app\requirements-nvidia.txt"'
  Pop $0
  ${If} $0 != 0
    MessageBox MB_ICONSTOP "Không tải được thư viện (pip trả về $0). Cần Internet để cài bản NVIDIA; chi tiết trong $INSTDIR\pip-install.log." /SD IDOK
    Abort
  ${EndIf}
  ; torch ships 2.6 GB of .lib files and headers for building C++ extensions;
  ; the app only loads its DLLs.
  Delete "$INSTDIR\python\Lib\site-packages\torch\lib\*.lib"
  RMDir /r "$INSTDIR\python\Lib\site-packages\torch\include"

  nsExec::ExecToLog '"$INSTDIR\python\python.exe" -c "import sys, torch; print(torch.__version__, torch.cuda.is_available()); sys.exit(0 if torch.cuda.is_available() else 3)"'
  Pop $0
  ${If} $0 != 0
    MessageBox MB_ICONEXCLAMATION "Không thấy GPU NVIDIA dùng được (cần driver mới). Voice TTS vẫn chạy, nhưng bằng CPU." /SD IDOK
  ${EndIf}

  CreateShortcut "$SMPROGRAMS\${NAME}.lnk" "${LAUNCH}" '${LAUNCH_ARGS}' "$INSTDIR\voice-tts.ico"
  ; Measured again now that the packages are in.
  ${GetSize} "$INSTDIR" "/S=0K" $0 $1 $2
  WriteRegDWORD HKLM "${UNINST_KEY}" "EstimatedSize" $0
SectionEnd
!endif

Section "Lối tắt trên Desktop" SecDesktop
  CreateShortcut "$DESKTOP\${NAME}.lnk" "${LAUNCH}" '${LAUNCH_ARGS}' "$INSTDIR\voice-tts.ico"
SectionEnd

Section "Uninstall"
  !insertmacro StopApp
  Delete "$SMPROGRAMS\${NAME}.lnk"
  Delete "$DESKTOP\${NAME}.lnk"
  ; Only what the installer put there. The HuggingFace cache and anything the
  ; user saved are elsewhere and stay.
!if "${VARIANT}" == "cpu"
  RMDir /r "$INSTDIR\_internal"  ; the model is in here
  Delete "$INSTDIR\${EXE}"
!else
  RMDir /r "$INSTDIR\python"     ; torch and every package pip put in
  RMDir /r "$INSTDIR\app"
  Delete "$INSTDIR\pip-install.log"
!endif
  Delete "$INSTDIR\voice-tts.ico"
  Delete "$INSTDIR\uninstall.exe"
  RMDir "$INSTDIR"
  DeleteRegKey HKLM "${UNINST_KEY}"
SectionEnd
