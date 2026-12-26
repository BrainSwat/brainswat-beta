// What stands in the place of a title bar, in the window program only. The buttons are drawn here and pressed there: a page
// cannot call the program, and Windows asks the program what lies under the pointer.
import { Copy, Minus, Square, X } from "lucide-react";
import { SHELL } from "./frame";

/** Holds the window by the empty space at its top. First in the page: what comes later is taken out of it (window.css). */
export const Hold = () => SHELL && <div className="hold" />;
export const Caption = () => SHELL === "windows" && <div className="caption" aria-hidden="true"><i className="min"><Minus size={15} strokeWidth={1.5} /></i>
  <i className="max"><Square size={12} strokeWidth={1.7} /><Copy size={13} strokeWidth={1.5} /></i><i className="close"><X size={16} strokeWidth={1.5} /></i></div>;
