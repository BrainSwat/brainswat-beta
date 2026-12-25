import { Component, type ReactNode } from "react";

/** Should a text be one the library cannot draw, it still stands there. */
export class Safe extends Component<{ children: ReactNode; patch: string }> {
  override state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  override render() { return this.state.failed ? <pre className="rawpatch">{this.props.patch}</pre> : this.props.children; }
}
