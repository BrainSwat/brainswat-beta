; The Windows installer; build.py calls it. For the current user only, without administrator rights.
;   /UPDATE  from the program's own update: shows only the progress and opens the program again
;   /TRIAL   writes no shortcut, no registry entry and nothing for signing in; use with /D=<folder> and BSWAT_APP_* set
Unicode true
!include MUI2.nsh
!include LogicLib.nsh
!include x64.nsh
!include FileFunc.nsh

Name "BrainSwat"
OutFile "${OUT}"
RequestExecutionLevel user
InstallDir "$LOCALAPPDATA\Programs\BrainSwat"
SetCompressor /SOLID lzma
SetCompressorDictSize 64
ManifestDPIAware true
UninstallButtonText "$(OUT_BUTTON)"
UninstallCaption "BrainSwat"
BrandingText "BrainSwat ${VERSION}"
SetFont "Segoe UI" 9
SetFont /LANG=2052 "Microsoft YaHei UI" 9
VIProductVersion "0.0.0.0"
VIAddVersionKey "ProductName" "BrainSwat"
VIAddVersionKey "ProductVersion" "${VERSION}"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "FileDescription" "BrainSwat Setup"
VIAddVersionKey "LegalCopyright" "Apache-2.0"

!define KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\BrainSwat"
; "Open with BrainSwat" in Explorer's menu: on a folder, and in the empty space of one that is open
!define MENU_ON "Software\Classes\Directory\shell\BrainSwat"
!define MENU_IN "Software\Classes\Directory\Background\shell\BrainSwat"
!define HELPER '"$INSTDIR\python\python.exe" -P -m ma_core.desktop'
!define WEBVIEW "Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
Var Update
Var Trial

!define MUI_ICON "${ICON}"
!define MUI_UNICON "${ICON}"
!define MUI_WELCOMEFINISHPAGE_BITMAP "side.bmp"
!define MUI_ABORTWARNING
!define MUI_PAGE_CUSTOMFUNCTION_PRE SkipWhenThere
!define MUI_PAGE_HEADER_TEXT "$(WHERE_TITLE)"
!define MUI_PAGE_HEADER_SUBTEXT " "
!define MUI_DIRECTORYPAGE_TEXT_TOP "$(WHERE_TEXT)"
!define MUI_DIRECTORYPAGE_TEXT_DESTINATION "$(WHERE_FOLDER)"
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!define MUI_PAGE_CUSTOMFUNCTION_PRE SkipWhenUpdating
!define MUI_FINISHPAGE_TITLE "$(DONE_TITLE)"
!define MUI_FINISHPAGE_TEXT "$(DONE_TEXT)"
!define MUI_FINISHPAGE_RUN "$INSTDIR\BrainSwat.exe"
!define MUI_FINISHPAGE_RUN_TEXT "$(DONE_OPEN)"
!define MUI_FINISHPAGE_SHOWREADME ""
!define MUI_FINISHPAGE_SHOWREADME_NOTCHECKED
!define MUI_FINISHPAGE_SHOWREADME_TEXT "$(DONE_DESKTOP)"
!define MUI_FINISHPAGE_SHOWREADME_FUNCTION DesktopShortcut
!insertmacro MUI_PAGE_FINISH
!define MUI_PAGE_HEADER_TEXT "$(OUT_TITLE)"
!define MUI_PAGE_HEADER_SUBTEXT " "
!define MUI_UNCONFIRMPAGE_TEXT_TOP "$(OUT_TEXT)"
!define MUI_UNCONFIRMPAGE_TEXT_LOCATION "$(OUT_FOLDER)"
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"
!insertmacro MUI_LANGUAGE "SimpChinese"

!macro Text name en zh
  LangString ${name} ${LANG_ENGLISH} "${en}"
  LangString ${name} ${LANG_SIMPCHINESE} "${zh}"
!macroend
!insertmacro Text WHERE_TITLE "Install BrainSwat" "安装 BrainSwat"
!insertmacro Text WHERE_TEXT "It is installed for you only and needs no administrator rights. Leave the folder as it is unless you want the program on another drive." "只装给当前用户，不需要管理员权限。文件夹一般不用改，想装到别的盘再点「浏览」。"
!insertmacro Text WHERE_FOLDER "Folder" "安装到"
!insertmacro Text OUT_TITLE "Uninstall BrainSwat" "卸载 BrainSwat"
!insertmacro Text OUT_TEXT "This stops BrainSwat and removes the program. Your own project folders are not touched. You will be asked whether to keep its tasks and conversations." "会停下 BrainSwat 并删掉程序。你自己的项目文件夹不受影响；任务和对话要不要留着，接下来会问你。"
!insertmacro Text OUT_FOLDER "Installed in" "安装位置"
!insertmacro Text OUT_BUTTON "Uninstall" "卸载"
!insertmacro Text DONE_TITLE "BrainSwat is installed" "BrainSwat 装好了"
!insertmacro Text DONE_TEXT "Closing the window leaves it running, so agents can go on working. It also starts in the background when you sign in to Windows. You can switch that off, or quit, in the menu of its icon at the bottom right of the screen." "关掉窗口后它还在运行，Agent 可以接着干活。登录 Windows 时它也会在后台启动。想关掉自启或者退出，点屏幕右下角它的图标，菜单里都有。"
!insertmacro Text DONE_OPEN "Open BrainSwat" "打开 BrainSwat"
!insertmacro Text DONE_DESKTOP "Put a shortcut on the desktop" "在桌面放一个快捷方式"
!insertmacro Text OPEN_WITH "Open with BrainSwat" "用 BrainSwat 打开"
!insertmacro Text STOPPING "Stopping BrainSwat…" "正在停止 BrainSwat…"
!insertmacro Text REMOVING "Removing the program's files…" "正在删除程序文件…"
!insertmacro Text COPYING "Copying files…" "正在复制文件…"
!insertmacro Text BUSY "BrainSwat is working on tasks. Going on cuts them off: they run again next time and use up one retry.$\n$\nGo on?" "BrainSwat 还有任务在跑。继续会让它们断掉：下次打开时重新跑，并算作用掉一次重试。$\n$\n要继续吗？"
!insertmacro Text STUCK "BrainSwat could not be stopped, so its files cannot be replaced. Quit it from its icon at the bottom right of the screen, then try again." "没能停下 BrainSwat，它的文件换不了。请从屏幕右下角它的图标退出，再点重试。"
!insertmacro Text NEEDS64 "BrainSwat needs a 64-bit Windows 10 or 11." "BrainSwat 需要 64 位的 Windows 10 或 11。"
!insertmacro Text NEEDSWEB "BrainSwat shows its window with Microsoft Edge WebView2, which this computer does not have. Open Microsoft's download page now? Choose the $\"Evergreen Bootstrapper$\", install it, then start this installer again." "BrainSwat 的窗口要用微软的 Edge WebView2，这台电脑上没有。现在打开微软的下载页吗？选「常青版引导程序（Evergreen Bootstrapper）」，装好后再运行这个安装包。"
!insertmacro Text DATA "Also delete your BrainSwat data on this computer?$\n$\nThat is every project's tasks and conversations, and work that was not delivered to your own folders yet. It cannot be brought back. Your own project folders are not touched.$\n$\nChoose No to keep it for a later installation." "把这台电脑上的 BrainSwat 数据也删掉吗？$\n$\n包括所有项目的任务和对话，以及还没交付到你自己文件夹里的成果，删了找不回来。你自己的项目文件夹不受影响。$\n$\n选「否」会留着，以后重装还能接着用。"

!macro ExplorerMenu key
  WriteRegStr HKCU "${key}" "" "$(OPEN_WITH)"
  WriteRegStr HKCU "${key}" "Icon" "$INSTDIR\BrainSwat.exe,0"
  WriteRegStr HKCU "${key}" "MultiSelectModel" "Single" ; else Explorer starts the program once for each folder
  WriteRegStr HKCU "${key}\command" "" '"$INSTDIR\BrainSwat.exe" --open "%V"'
!macroend

!macro Common un
; Ask when work would be cut off, then stop everything that runs from the folder.
Function ${un}MakeWay
  IfFileExists "$INSTDIR\python\python.exe" 0 gone
  DetailPrint "$(STOPPING)"
  ${If} $Update == ""
    nsExec::Exec '${HELPER} is-busy'
    Pop $0
    ${If} $0 == 10
      MessageBox MB_YESNO|MB_ICONQUESTION|MB_DEFBUTTON2 "$(BUSY)" /SD IDYES IDYES +2
      Abort
    ${EndIf}
  ${EndIf}
  again:
  nsExec::Exec '${HELPER} make-way'
  Pop $0
  ${If} $0 != 0
    MessageBox MB_RETRYCANCEL|MB_ICONEXCLAMATION "$(STUCK)" /SD IDCANCEL IDRETRY again
    Abort
  ${EndIf}
  gone:
FunctionEnd

; Only what an installation put there; whatever else lies in the folder stays.
Function ${un}RemoveFiles
  IfFileExists "$INSTDIR\files.txt" 0 none
  DetailPrint "$(REMOVING)"
  SetDetailsPrint none
  FileOpen $1 "$INSTDIR\files.txt" r
  next:
    FileRead $1 $0
    StrCmp $0 "" end
    StrCpy $0 $0 -2
    StrCpy $2 $0 1 -1
    StrCmp $2 "\" folder
    Delete "$INSTDIR\$0"
    Goto next
  folder:
    RMDir "$INSTDIR\$0"
    Goto next
  end:
  FileClose $1
  Delete "$INSTDIR\files.txt"
  SetDetailsPrint both
  none:
FunctionEnd
!macroend
!insertmacro Common ""
!insertmacro Common "un."

Function .onInit
  ${IfNot} ${RunningX64}
    MessageBox MB_OK|MB_ICONSTOP "$(NEEDS64)"
    Abort
  ${EndIf}
  ${GetParameters} $0
  ClearErrors
  ${GetOptions} $0 "/UPDATE" $1
  ${IfNot} ${Errors}
    StrCpy $Update 1
  ${EndIf}
  ClearErrors
  ${GetOptions} $0 "/TRIAL" $1
  ${IfNot} ${Errors}
    StrCpy $Trial 1
  ${EndIf}
  ReadRegStr $0 HKLM "SOFTWARE\WOW6432Node\${WEBVIEW}" "pv"
  ReadRegStr $1 HKCU "Software\${WEBVIEW}" "pv"
  ${If} "$0$1" == ""
  ${OrIf} "$0$1" == "0.0.0.0"
    MessageBox MB_YESNO|MB_ICONINFORMATION "$(NEEDSWEB)" /SD IDNO IDNO +2
    ExecShell "open" "https://developer.microsoft.com/microsoft-edge/webview2/"
    Abort
  ${EndIf}
  ${If} $Trial == ""
    ReadRegStr $0 HKCU "${KEY}" "InstallLocation"
    ${If} $0 != ""
    ${AndIf} ${FileExists} "$0\BrainSwat.exe"
      StrCpy $INSTDIR $0
    ${EndIf}
  ${EndIf}
FunctionEnd

; A newer version goes where the last one is.
Function SkipWhenThere
  ${If} $Update != ""
  ${OrIf} ${FileExists} "$INSTDIR\files.txt"
    Abort
  ${EndIf}
FunctionEnd

Function SkipWhenUpdating
  ${If} $Update != ""
    Abort
  ${EndIf}
FunctionEnd

Function DesktopShortcut
  CreateShortCut "$DESKTOP\BrainSwat.lnk" "$INSTDIR\BrainSwat.exe"
FunctionEnd

Section
  SetOutPath $TEMP
  Call MakeWay
  Call RemoveFiles
  DetailPrint "$(COPYING)"
  SetDetailsPrint none
  SetOutPath $INSTDIR
  File /r "${STAGE}/*"
  SetDetailsPrint both
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  ${If} $Trial == ""
    CreateShortCut "$SMPROGRAMS\BrainSwat.lnk" "$INSTDIR\BrainSwat.exe"
    !insertmacro ExplorerMenu "${MENU_ON}"
    !insertmacro ExplorerMenu "${MENU_IN}"
    WriteRegStr HKCU "${KEY}" "DisplayName" "BrainSwat"
    WriteRegStr HKCU "${KEY}" "DisplayVersion" "${VERSION}"
    WriteRegStr HKCU "${KEY}" "DisplayIcon" "$INSTDIR\BrainSwat.exe"
    WriteRegStr HKCU "${KEY}" "Publisher" "BrainSwat"
    WriteRegStr HKCU "${KEY}" "InstallLocation" "$INSTDIR"
    WriteRegStr HKCU "${KEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
    WriteRegStr HKCU "${KEY}" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
    WriteRegDWORD HKCU "${KEY}" "EstimatedSize" ${SIZE_KB}
    WriteRegDWORD HKCU "${KEY}" "NoModify" 1
    WriteRegDWORD HKCU "${KEY}" "NoRepair" 1
  ${Else}
    FileOpen $0 "$INSTDIR\trial.txt" w
    FileClose $0
  ${EndIf}
  ${If} $Update != ""
    SetAutoClose true
  ${EndIf}
SectionEnd

Function .onInstSuccess
  ${If} $Update != ""
    Exec '"$INSTDIR\BrainSwat.exe"'
  ${EndIf}
FunctionEnd

; An update that could not go through leaves the version that was there running.
Function .onInstFailed
  ${If} $Update != ""
  ${AndIf} ${FileExists} "$INSTDIR\files.txt"
    Exec '"$INSTDIR\BrainSwat.exe"'
  ${EndIf}
FunctionEnd

Function un.onInit
  ${If} ${FileExists} "$INSTDIR\trial.txt"
    StrCpy $Trial 1
  ${EndIf}
FunctionEnd

Section Uninstall
  SetOutPath $TEMP
  Call un.MakeWay
  nsExec::Exec '${HELPER} uninstall'
  Pop $0
  Call un.RemoveFiles
  Delete "$INSTDIR\trial.txt"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
  ${If} $Trial == ""
    Delete "$SMPROGRAMS\BrainSwat.lnk"
    Delete "$DESKTOP\BrainSwat.lnk"
    DeleteRegKey HKCU "${KEY}"
    DeleteRegKey HKCU "${MENU_ON}"
    DeleteRegKey HKCU "${MENU_IN}"
    ${If} ${FileExists} "$LOCALAPPDATA\BrainSwat\app\*.*"
      MessageBox MB_YESNO|MB_ICONEXCLAMATION|MB_DEFBUTTON2 "$(DATA)" /SD IDNO IDNO +2
      RMDir /r "$LOCALAPPDATA\BrainSwat\app"
    ${EndIf}
  ${EndIf}
SectionEnd
