#pragma once
// Phaser jedro in barve za Planet6 LightPassMixer (v2).
// Ciste funkcije brez stanja in alokacij: poceni v vsakem frame-u, testabilne brez OpenGL.
//
// Model kot na luckarskih mizah (grandMA3 phaser, MagicQ FX):
//  - Rate je mreza v beatih: dolzina enega "udarca" (korak chase-a, blisk strobe-a, val).
//  - Phase je zamik med sosednjima fiksturama v stopinjah enega Rate:
//    360 = naslednja fikstura en Rate kasneje (klasicen chase), 0 = vse hkrati.
//    Strobe in Random ne upostevata Phase in Dir: strobe blisne vse izbrane fiksture hkrati.
//  - Cikel efekta je celo stevilo Rate-ov, zato vsak cikel zacne na mrezi beata.
//  - Size 0 = efekt nima vpliva (nivo 1), 100 % = poln efekt.
//  - Vrstni red fikstur = vrstni red izbire (skupine po vrsti, v skupini fiksture po vrsti),
//    Dir ga preslika (nazaj, ping-pong, iz sredine ven, v sredino, nakljucno).

#include <cmath>
#include <cstdint>

namespace lpm
{
// ------------------------------------------------------------------ oblike in smeri
enum Form : int
{
	FORM_CHASE = 0,
	FORM_WAVE,
	FORM_PULSE,
	FORM_STROBE,
	FORM_RAMP,
	FORM_RANDOM,
	FORM_COUNT
};
static const char* const kFormNames[ FORM_COUNT ] = { "Chase", "Wave", "Pulse", "Strobe", "Ramp", "Random" };

enum Dir : int
{
	DIR_FWD = 0,
	DIR_BACK,
	DIR_BOUNCE,
	DIR_OUT,
	DIR_IN,
	DIR_RANDOM,
	DIR_COUNT
};
static const char* const kDirNames[ DIR_COUNT ] = { "Fwd", "Back", "Bounce", "Out", "In", "Random" };

// Rate: koliko beatov traja en udarec
static const int kRateCount                       = 8;
static const char* const kRateNames[ kRateCount ] = { "4 bars", "2 bars", "1 bar", "2 beats", "1 beat", "1/2 beat", "1/4 beat", "1/8 beat" };
static const double kRateBeats[ kRateCount ]      = { 16.0, 8.0, 4.0, 2.0, 1.0, 0.5, 0.25, 0.125 };

// Hiter celostevilski hash (lowbias32)
inline uint32_t Hash32( uint32_t x )
{
	x ^= x >> 16;
	x *= 0x7feb352dU;
	x ^= x >> 15;
	x *= 0x846ca68bU;
	x ^= x >> 16;
	return x;
}

inline double Frac( double x )
{
	return x - std::floor( x );
}

inline int Clampi( int v, int lo, int hi )
{
	return v < lo ? lo : ( v > hi ? hi : v );
}

// Polozaji fiksture k (od n) v zaporedju glede na smer. Vrne stevilo polozajev (1 ali 2,
// ping-pong ima vmesne fiksture dvakrat) in v nEff dolzino zaporedja.
inline int FixturePositions( int dir, int k, int n, uint32_t seed, float pos[ 2 ], int& nEff )
{
	if( n <= 1 )
	{
		pos[ 0 ] = 0.0f;
		nEff     = 1;
		return 1;
	}
	switch( dir )
	{
	default:
	case DIR_FWD:
		pos[ 0 ] = (float)k;
		nEff     = n;
		return 1;
	case DIR_BACK:
		pos[ 0 ] = (float)( n - 1 - k );
		nEff     = n;
		return 1;
	case DIR_OUT:
	case DIR_IN:
	{
		// simetricni fiksturi imata isto fazo (kot wings 2)
		const double c   = 0.5 * (double)( n - 1 );
		const int outPos = (int)std::floor( std::fabs( (double)k - c ) );
		nEff             = ( n + 1 ) / 2;
		pos[ 0 ]         = (float)( dir == DIR_OUT ? outPos : ( nEff - 1 - outPos ) );
		return 1;
	}
	case DIR_BOUNCE:
		nEff     = 2 * n - 2;
		pos[ 0 ] = (float)k;
		if( k == 0 || k == n - 1 )
			return 1;
		pos[ 1 ] = (float)( 2 * n - 2 - k );
		return 2;
	case DIR_RANDOM:
	{
		// stabilna nakljucna permutacija: rang hash-a med vsemi fiksturami
		const uint32_t hk = Hash32( (uint32_t)k * 0x9E3779B9U ^ seed );
		int rank          = 0;
		for( int j = 0; j < n; ++j )
		{
			const uint32_t hj = Hash32( (uint32_t)j * 0x9E3779B9U ^ seed );
			if( hj < hk || ( hj == hk && j < k ) )
				++rank;
		}
		pos[ 0 ] = (float)rank;
		nEff     = n;
		return 1;
	}
	}
}

// Oblika vala za fiksturo: h = cas od njenega udarca (v Rate-ih), u = delez cikla, C = cikel v Rate-ih.
inline float Waveform( int form, double h, double u, double C, float width )
{
	switch( form )
	{
	default:
	case FORM_CHASE:
	{
		// prizgana en Rate, nato linearni rep dolzine width * (C - 1)
		if( h < 1.0 )
			return 1.0f;
		const double tail = (double)width * ( C - 1.0 );
		if( tail <= 1e-6 )
			return 0.0f;
		const double v = 1.0 - ( h - 1.0 ) / tail;
		return v > 0.0 ? (float)v : 0.0f;
	}
	case FORM_WAVE:
	{
		// kosinus z vrhom ob udarcu; manjsi width = ozji vrh
		const double base = 0.5 + 0.5 * std::cos( 6.283185307179586 * u );
		const double e    = 1.0 + 7.0 * ( 1.0 - (double)width );
		return (float)std::pow( base, e );
	}
	case FORM_PULSE:
	{
		const double L = width > 0.02f ? (double)width : 0.02;
		if( h >= L )
			return 0.0f;
		const double v = 1.0 - h / L;
		return (float)( v * v * v );
	}
	case FORM_STROBE:
	{
		// trd blisk na zacetku vsakega Rate; prizgan duty = 5 do 50 % enega Rate (Width 0 do 100 %).
		// FxLevel klice to z h = delez trenutnega Rate, enako za vse fiksture.
		const double duty = 0.05 + 0.45 * (double)width;
		return h < duty ? 1.0f : 0.0f;
	}
	case FORM_RAMP:
	{
		const double L = ( width > 0.02f ? (double)width : 0.02 ) * C;
		return h < L ? (float)( 1.0 - h / L ) : 0.0f;
	}
	}
}

struct FxParams
{
	int form        = FORM_CHASE;
	double rate     = 1.0;  // beatov na udarec
	float size      = 1.0f; // 0..1
	float phaseDeg  = 360.0f;
	float width     = 0.5f; // 0..1
	int dir         = DIR_FWD;
	uint32_t seed   = 1;
};

// Nivo fiksture i (od n v izbiri) za dimmer FX: 1 - size + size * val.
inline float FxLevel( const FxParams& p, double beats, int i, int n )
{
	if( p.size <= 0.0f || n < 1 || !( p.rate > 0.0 ) )
		return 1.0f;
	const double t = beats / p.rate;
	float w        = 0.0f;
	if( p.form == FORM_RANDOM )
	{
		// width 0 = ena nakljucna fikstura na udarec, vec = verjetnost, da je fikstura prizgana
		const uint32_t step = (uint32_t)(int64_t)std::floor( t );
		if( p.width < 0.01f )
			w = (int)( Hash32( step * 0x9E3779B9U ^ p.seed ) % (uint32_t)n ) == i ? 1.0f : 0.0f;
		else
		{
			const uint32_t h = Hash32( step * 0x9E3779B9U ^ p.seed ^ ( (uint32_t)i * 0x85EBCA6BU ) );
			w                = ( h & 0xFFFFFF ) < (uint32_t)( p.width * 16777215.0f ) ? 1.0f : 0.0f;
		}
	}
	else if( p.form == FORM_STROBE )
	{
		// Strobe: vse izbrane fiksture blisnejo hkrati ob vsakem Rate. Phase in Dir ne vplivata
		// (sicer bi blisk tekel od fiksture do fiksture kot chase in bi bil videti kot Pulse).
		// Enako kot prej pri Phase 0, le brez FixturePositions, zato ni drazje.
		const double u = Frac( t );
		w              = Waveform( FORM_STROBE, u, u, 1.0, p.width );
	}
	else
	{
		float pos[ 2 ];
		int nEff         = 1;
		const int cnt    = FixturePositions( p.dir, i, n, p.seed, pos, nEff );
		const double ph  = (double)p.phaseDeg / 360.0;
		double C         = std::ceil( (double)nEff * ph - 1e-6 );
		C                = C < 1.0 ? 1.0 : C;
		for( int c = 0; c < cnt; ++c )
		{
			const double local = t - (double)pos[ c ] * ph;
			const double u     = Frac( local / C );
			const float v      = Waveform( p.form, u * C, u, C, p.width );
			w                  = v > w ? v : w;
		}
	}
	return 1.0f - p.size + p.size * w;
}

// ------------------------------------------------------------------ fade (glajenje)
// En korak glajenja barve passa (linearni RGB) proti cilju. Vsi trije kanali se premaknejo z
// istim faktorjem, zato se barva med fade-om ne spremeni. Krivulja je eksponentna (kot zarnica),
// s ciljem 1 % razdalje ob zacetku fade-a (ref) cez tarco, zato se konca v koncnem casu,
// priblizno ln(101) / rate korakov, ne glede na svetlost. ref je stanje na pass (0 = miruje).
inline void FadeStep( float s[ 3 ], const float target[ 3 ], float& ref, float attack, float release )
{
	float D = 0.0f, sumT = 0.0f, sumS = 0.0f;
	for( int c = 0; c < 3; ++c )
	{
		const float d = std::fabs( target[ c ] - s[ c ] );
		D             = d > D ? d : D;
		sumT += target[ c ];
		sumS += s[ c ];
	}
	if( D <= 1e-6f )
	{
		s[ 0 ] = target[ 0 ];
		s[ 1 ] = target[ 1 ];
		s[ 2 ] = target[ 2 ];
		ref    = 0.0f;
		return;
	}
	ref              = D > ref ? D : ref;
	const float rate = sumT > sumS ? attack : release;
	const float k    = rate * ( 1.0f + 0.01f * ref / D );
	if( k >= 1.0f )
	{
		s[ 0 ] = target[ 0 ];
		s[ 1 ] = target[ 1 ];
		s[ 2 ] = target[ 2 ];
		ref    = 0.0f;
		return;
	}
	for( int c = 0; c < 3; ++c )
		s[ c ] += ( target[ c ] - s[ c ] ) * k;
}

// ------------------------------------------------------------------ barve
// sRGB -> linearno (natancna krivulja), za barve iz color pickerja
inline float SrgbToLinear( float c )
{
	return c <= 0.04045f ? c / 12.92f : std::pow( ( c + 0.055f ) / 1.055f, 2.4f );
}

// HSV (vse 0..1) -> RGB v sRGB prostoru
inline void HsvToRgb( float h, float s, float v, float out[ 3 ] )
{
	h        = h - std::floor( h );
	float hh = h * 6.0f;
	int i    = (int)hh;
	float f  = hh - (float)i;
	float p  = v * ( 1.0f - s );
	float q  = v * ( 1.0f - s * f );
	float u  = v * ( 1.0f - s * ( 1.0f - f ) );
	switch( i % 6 )
	{
	case 0: out[ 0 ] = v; out[ 1 ] = u; out[ 2 ] = p; break;
	case 1: out[ 0 ] = q; out[ 1 ] = v; out[ 2 ] = p; break;
	case 2: out[ 0 ] = p; out[ 1 ] = v; out[ 2 ] = u; break;
	case 3: out[ 0 ] = p; out[ 1 ] = q; out[ 2 ] = v; break;
	case 4: out[ 0 ] = u; out[ 1 ] = p; out[ 2 ] = v; break;
	default: out[ 0 ] = v; out[ 1 ] = p; out[ 2 ] = q; break;
	}
}

// OKLab (Bjoern Ottosson): zaznavno enakomeren prostor za prehode med barvami.
// Svetloba se se vedno sesteva linearno (passi); OKLab uporabljamo samo za izbiro barve
// med dvema barvama palete, da prehod ne gre skozi blatno temno sredino.
struct Lab
{
	float L = 0.0f, a = 0.0f, b = 0.0f;
};

inline Lab LinearToOklab( float r, float g, float bl )
{
	const float l = std::cbrt( 0.4122214708f * r + 0.5363325363f * g + 0.0514459929f * bl );
	const float m = std::cbrt( 0.2119034982f * r + 0.6806995451f * g + 0.1073969566f * bl );
	const float s = std::cbrt( 0.0883024619f * r + 0.2817188376f * g + 0.6299787005f * bl );
	Lab o;
	o.L = 0.2104542553f * l + 0.7936177850f * m - 0.0040720468f * s;
	o.a = 1.9779984951f * l - 2.4285922050f * m + 0.4505937099f * s;
	o.b = 0.0259040371f * l + 0.7827717662f * m - 0.8086757660f * s;
	return o;
}

inline void OklabToLinear( const Lab& c, float out[ 3 ] )
{
	const float l_ = c.L + 0.3963377774f * c.a + 0.2158037573f * c.b;
	const float m_ = c.L - 0.1055613458f * c.a - 0.0638541728f * c.b;
	const float s_ = c.L - 0.0894841775f * c.a - 1.2914855480f * c.b;
	const float l = l_ * l_ * l_, m = m_ * m_ * m_, s = s_ * s_ * s_;
	out[ 0 ] = std::fmax( 0.0f, 4.0767416621f * l - 3.3077115913f * m + 0.2309699292f * s );
	out[ 1 ] = std::fmax( 0.0f, -1.2684380046f * l + 2.6097574011f * m - 0.3413193965f * s );
	out[ 2 ] = std::fmax( 0.0f, -0.0041960863f * l - 0.7034186147f * m + 1.7076147010f * s );
}

inline Lab MixLab( const Lab& x, const Lab& y, float t )
{
	Lab o;
	o.L = x.L + ( y.L - x.L ) * t;
	o.a = x.a + ( y.a - x.a ) * t;
	o.b = x.b + ( y.b - x.b ) * t;
	return o;
}

// Barva iz color pickerja (HSB, sRGB) -> OKLab, svetlost (Bri) obravnavamo posebej
inline Lab PickerToOklab( float hue, float sat )
{
	float rgb[ 3 ];
	HsvToRgb( hue, sat, 1.0f, rgb );
	return LinearToOklab( SrgbToLinear( rgb[ 0 ] ), SrgbToLinear( rgb[ 1 ] ), SrgbToLinear( rgb[ 2 ] ) );
}

// Barva iz color pickerja (HSB, sRGB) -> OKLab, skupaj s svetlostjo (Color A in B palete A-B)
inline Lab PickerToOklab( float hue, float sat, float bri )
{
	float rgb[ 3 ];
	HsvToRgb( hue, sat, bri, rgb );
	return LinearToOklab( SrgbToLinear( rgb[ 0 ] ), SrgbToLinear( rgb[ 1 ] ), SrgbToLinear( rgb[ 2 ] ) );
}

// Barvni efekt
enum ColMode : int
{
	COL_STATIC = 0,// barve palete razporejene cez fiksture, brez gibanja
	COL_STEP,      // vsak Rate naslednja barva (trd preskok)
	COL_FADE,      // vsak Rate naslednja barva (mehak prehod v OKLab)
	COL_MODE_COUNT
};
static const char* const kColModeNames[ COL_MODE_COUNT ] = { "Static", "Step", "Fade" };

// Palete. "A-B" uporabi Color A in Color B (HSB izbirnika), ostale so fiksne (sRGB hex).
static const int kPaletteCount   = 8;
static const int kPaletteMaxStop = 6;
struct PaletteDef
{
	const char* name;
	int count;
	uint32_t hex[ kPaletteMaxStop ];
};
static const PaletteDef kPalettes[ kPaletteCount ] = {
	{ "A-B", 2, { 0, 0 } },
	{ "Rainbow", 6, { 0xFF0000, 0xFFFF00, 0x00FF00, 0x00FFFF, 0x0000FF, 0xFF00FF } },
	{ "Fire", 3, { 0xFF1A00, 0xFF6A00, 0xFFB000 } },
	{ "Ice", 3, { 0xFFFFFF, 0x40E0FF, 0x0040FF } },
	{ "Neon", 3, { 0xFF00C8, 0x00F0FF, 0x7A00FF } },
	{ "Sunset", 3, { 0xFF7A00, 0xFF2A6D, 0x7B2CFF } },
	{ "Warm-Cool", 3, { 0xFFB46B, 0xFFFFFF, 0xBFD8FF } },
	{ "RGB", 3, { 0xFF0000, 0x00FF00, 0x0000FF } },
};

inline Lab HexToOklab( uint32_t hex )
{
	return LinearToOklab( SrgbToLinear( (float)( ( hex >> 16 ) & 255 ) / 255.0f ), SrgbToLinear( (float)( ( hex >> 8 ) & 255 ) / 255.0f ),
						  SrgbToLinear( (float)( hex & 255 ) / 255.0f ) );
}

// Barva palete za fiksturo i v barvni izbiri. t = cas v Rate-ih, phaseSteps = Col Phase / 360
// (1 = naslednja fikstura dobi naslednjo barvo palete).
inline Lab PaletteColor( const Lab* stops, int m, int mode, double t, int i, double phaseSteps )
{
	if( m < 1 )
		return Lab();
	double x;
	if( mode == COL_STATIC )
		x = (double)i * phaseSteps;
	else if( mode == COL_STEP )
		x = std::floor( t ) + (double)i * phaseSteps;
	else
		x = t + (double)i * phaseSteps;
	const double f = std::floor( x );
	int a          = (int)( (int64_t)f % m );
	if( a < 0 )
		a += m;
	if( mode == COL_STEP )
		return stops[ a ];
	const int b = ( a + 1 ) % m;
	return MixLab( stops[ a ], stops[ b ], (float)( x - f ) );
}

}// namespace lpm
