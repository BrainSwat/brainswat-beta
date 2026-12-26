// The icons, one set of one weight. The names say what they stand for here.
import {
  Archive, ArrowLeft, ArrowRight, ArrowUp, Check, ChevronDown, ChevronsUpDown, Copy, Download, Ellipsis, Expand, Eye, FileText, Flag, FlaskConical, Folder, FolderPlus, GitBranch, GitMerge, Globe, History, Inbox, Languages, Link2, LockOpen, MessageSquare, MessageSquareWarning, Monitor, Moon, Network, PanelLeft, PanelsTopLeft, Pause, Pencil, Play, Plus, RefreshCw, Search, Settings, Shrink, SlidersHorizontal, Square, SquarePen, Sun, Trash2, TriangleAlert, Undo2, Wrench, X,
  ChevronRight, Columns2, Diff, FileCode, Film, Image as Picture, Music, PanelLeftClose, PanelRightClose, PanelRightOpen, PenLine, SquareArrowOutUpRight, Workflow, Paperclip, Blocks, ArrowLeftRight, NotebookPen,
} from "lucide-react";

export const ICONS = {
  board: PanelsTopLeft, machine: Monitor, classic: SlidersHorizontal, close: X, down: ChevronDown, report: MessageSquareWarning, chat: MessageSquare, grow: Expand, shrink: Shrink, get: Download, renew: RefreshCw, folder: Folder, plus: Plus, up: ArrowUp, history: History, check: Check, copy: Copy, more: Ellipsis, branch: GitBranch, play: Play, flag: Flag, pause: Pause, back: Undo2, warn: TriangleAlert, archive: Archive, pen: SquarePen, link: Link2, left: ArrowLeft, side: PanelLeft, search: Search, file: FileText, gear: Settings, open: FolderPlus, updown: ChevronsUpDown, trash: Trash2, stop: Square, flask: FlaskConical, merge: GitMerge, eye: Eye, net: Globe, unlock: LockOpen, plans: Network, works: Wrench, edit: Pencil, right: ArrowRight, inbox: Inbox, sun: Sun, moon: Moon, words: Languages,
  into: ChevronRight, window: SquareArrowOutUpRight, halves: Columns2, whole: PanelLeftClose, unfold: PanelRightOpen, fold: PanelRightClose, code: FileCode, film: Film, picture: Picture, sound: Music, canvas: Workflow, ask: PenLine, diff: Diff, notes: NotebookPen, skills: Blocks, swap: ArrowLeftRight, clip: Paperclip,
};
export type IconName = keyof typeof ICONS;
export function Icon({ name, size = 16 }: { name: IconName; size?: number }) {
  const Drawn = ICONS[name];
  return <Drawn className="i" size={size} strokeWidth={1.75} aria-hidden="true" />;
}
