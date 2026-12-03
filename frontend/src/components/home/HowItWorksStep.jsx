export default function HowItWorksStep({ number, title, children }) {
  return (
    <li className="rounded-xl border border-[#31534B] bg-gradient-to-b from-[#103632] to-[#0B2926] p-6 shadow-lg shadow-black/20">
      <span className="inline-flex h-9 w-9 items-center justify-center rounded-full bg-[#E8C982] font-semibold text-[#071B1A]">
        {number}
      </span>
      <h3 className="mt-4 font-serif text-lg text-[#F7F4EC]">{title}</h3>
      <p className="mt-2 text-sm text-[#B9C8C0]">{children}</p>
    </li>
  );
}
