# Look at files

English · [中文](../../zh/guides/preview-files.md)

Pictures, documents and web pages your agents make open in the workbench; there is no branch to fetch. There are three ways in:

- **"Files" in the sidebar** shows the whole project. It opens the agents' newest code and can switch to "Main branch". Files that agents added or changed are marked "new" and "edited".
- **The conversation** shows pictures, sound and films directly, and the beginning of a new Markdown document. File names in the orchestrator's replies open too. A task's own conversation has the files that task made.
- **"See changes"** lists every changed file; "Preview" shows how it looks. A changed picture or web page can be shown "Before and after, side by side".

You see files that are committed to git, and you cannot edit them here. The "⋯" menu of a file has:

- **"Have an agent change this file"**: its name goes into the message box, and you write what to change.
- **"Open in VS Code"**, or Cursor; on Windows without either, Notepad. Only on the computer BrainSwat runs on, and only for text files. It opens the copy in your own folder, so a file an agent added is there only after you deliver.

How tabs work is in [Working in the workbench](workbench.md#tabs-and-split-view).

## What can be shown

| Type | Limit |
| --- | --- |
| Pictures (PNG, JPG, GIF, WebP, AVIF, BMP, ICO, SVG) | 50 MB |
| PDF | 100 MB |
| Markdown, plain text | 2 MB, 1 MB |
| Web pages (HTML) | 5 MB |
| Audio, video | 500 MB, 2 GB |
| Word, Excel, PowerPoint (needs installing, see below) | 50 MB |

Other types and larger files can be downloaded, both the version before and the one after. Which audio and video formats play depends on your browser.

## Markdown

The workbench shows Markdown laid out, with the project's own pictures. A link to another file opens it in a tab of its own. Pictures on the web appear as links, so reading a file never contacts another site. The HTML tags READMEs use for layout are laid out too; other tags, such as scripts, are shown as text.

## Web pages

Agents write these pages, so they open in an isolated frame that cannot read your sign-in or act in BrainSwat. By default scripts run and the network is off. You can turn scripts off, or allow https sites; the choice lasts for that one preview. Project files a page refers to are included; files its scripts load later are not.

## Office documents

Open "Connections" at the bottom left and click "Download and install LibreOffice" under "Office file preview". BrainSwat downloads about 203 MB from LibreOffice's official site into the data directory, where it takes about 750 MB. No administrator password is needed. System libraries and a Chinese font, if missing, come from the system's own apt sources and also stay in the data directory. It is put into use only after a test document converts.

Files are converted to PDF on the computer that runs BrainSwat and are not uploaded. Macros and outside links in a document do nothing. The first opening takes a few seconds; after that it is immediate. Spreadsheets appear as printed pages, and the layout may differ slightly from Office.

The one-click install works on Linux and WSL (x86_64 and ARM64, glibc 2.28 or newer). On a distribution without apt, first install the libraries the message names. On macOS and Windows, install LibreOffice yourself, then click "Use the installed LibreOffice". Those two systems and ARM64 have not been tested yet.
