export default function CricketBrandMark({ size = 28, variant = 'ivory' }) {
    const strokeMain = variant === 'forest' ? '#20543C' : '#FFFDF7'
    const accentGold = variant === 'forest' ? '#947333' : '#B59450'

    return (
        <svg
            width={size}
            height={size}
            viewBox="0 0 36 36"
            fill="none"
            xmlns="http://www.w3.org/2000/svg"
            aria-hidden="true"
        >
            <rect
                x="1.5"
                y="1.5"
                width="33"
                height="33"
                rx="7"
                stroke={accentGold}
                strokeWidth="1.5"
            />
            {/* Three traditional cricket stumps and bails */}
            <line x1="12" y1="10" x2="12" y2="27" stroke={strokeMain} strokeWidth="1.8" strokeLinecap="round" />
            <line x1="18" y1="10" x2="18" y2="27" stroke={strokeMain} strokeWidth="1.8" strokeLinecap="round" />
            <line x1="24" y1="10" x2="24" y2="27" stroke={strokeMain} strokeWidth="1.8" strokeLinecap="round" />
            <line x1="11.2" y1="10" x2="17.2" y2="10" stroke={accentGold} strokeWidth="1.8" strokeLinecap="round" />
            <line x1="18.8" y1="10" x2="24.8" y2="10" stroke={accentGold} strokeWidth="1.8" strokeLinecap="round" />
            {/* Restrained cricket ball seam emblem */}
            <circle cx="26.5" cy="24.5" r="4.5" fill={accentGold} />
            <path
                d="M23.7 22.3C25.3 23.8 27.7 25.2 29.3 26.7"
                stroke={variant === 'forest' ? '#FFFDF7' : '#203A2B'}
                strokeWidth="1.1"
                strokeLinecap="round"
                strokeDasharray="1.3 1.3"
            />
        </svg>
    )
}
