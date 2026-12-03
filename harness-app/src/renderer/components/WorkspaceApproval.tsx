import PermissionCard from "./PermissionCard";
import { useStudio } from "../studio";

export default function WorkspaceApproval() {
  const { approval, resolveApproval, submit } = useStudio();
  return approval?.source === "workspace" ? <PermissionCard key={approval.id} approval={approval} decide={resolveApproval} steer={submit} /> : null;
}
