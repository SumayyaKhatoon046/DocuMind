export default function FeatureCard({ icon: Icon, title, children }) {
  return (
    <article className="rounded-xl border border-[#31534B] bg-gradient-to-b from-[#103632] to-[#0B2926] p-6 shadow-lg shadow-black/20 transition-colors hover:border-[#E8C982]/50">
      {Icon && (
        <span className="inline-flex h-11 w-11 items-center justify-center rounded-lg bg-[#16443D] text-[#E8C982]">
          <Icon className="h-5 w-5" aria-hidden="true" />
        </span>
      )}
      <h3 className="mt-4 font-serif text-xl text-[#F7F4EC]">{title}</h3>
      <p className="mt-2 text-sm text-[#B9C8C0]">{children}</p>
    </article>
  );
}
