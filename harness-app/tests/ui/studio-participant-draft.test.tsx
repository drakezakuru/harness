// @vitest-environment jsdom
import {act,cleanup,fireEvent,render,screen} from "@testing-library/react";
import {afterEach,expect,it} from "vitest";
import {StudioProvider,useStudio} from "../../src/renderer/studio";
import RightTabbedPane from "../../src/renderer/shell/RightTabbedPane";

afterEach(()=>{cleanup();localStorage.clear();});
it("keeps a participant note when the inspector is hidden, scopes it per thread and participant, and clears it only after submission",()=>{
  let studio!:ReturnType<typeof useStudio>;
  function Host(){studio=useStudio();return studio.tab?<RightTabbedPane/>:null;}
  const note=()=>screen.getByRole("textbox",{name:"Local thread note"}) as HTMLTextAreaElement;
  render(<StudioProvider><Host/></StudioProvider>);
  act(()=>studio.openExample()); const first=studio.thread!.id;
  act(()=>studio.openTab("agent:Design")); fireEvent.change(note(),{target:{value:"Keep the brand name"}});
  act(()=>studio.hidePane());
  const pending=new Event("beforeunload",{cancelable:true}); window.dispatchEvent(pending); expect(pending.defaultPrevented).toBe(true);
  act(()=>studio.openTab("agent:Review")); expect(note().value).toBe("");
  act(()=>studio.openTab("agent:Design")); expect(note().value).toBe("Keep the brand name");
  act(()=>studio.openExample()); act(()=>studio.openTab("agent:Design")); expect(note().value).toBe("");
  act(()=>studio.selectThread(first)); expect(note().value).toBe("Keep the brand name");
  fireEvent.click(screen.getByRole("button",{name:"Add note"})); expect(note().value).toBe("");
  expect(studio.thread!.messages.filter(m=>m.role==="user").at(-1)?.text).toBe("Design — Keep the brand name");
});
