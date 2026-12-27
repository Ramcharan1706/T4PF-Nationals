/** The API is authoritative. While its policy is unknown, allow the user to
 * supply a code if they have one; the backend enforces any required policy. */
export function inviteFieldMode(role: string, required: boolean | null): "hidden" | "required" | "optional" {
  if (role !== "therapist" || required === false) return "hidden";
  return required === true ? "required" : "optional";
}
