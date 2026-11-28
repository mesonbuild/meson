#pragma once

#ifdef MESON_SAMPLE_SHARED
	#ifdef MESON_SAMPLE_WINDOWS
		#ifdef MESON_SAMPLE_EXPORTS
			/* We are building this library */
			#define MESON_SAMPLE_API __declspec(dllexport)
		#else
			/* We are using this library */
			#define MESON_SAMPLE_API __declspec(dllimport)
		#endif
    #else
        #define MESON_SAMPLE_API
	#endif
#else
    #define MESON_SAMPLE_API
#endif

namespace MesonCmake
{
    class MESON_SAMPLE_API Sample
    {
    public:
        static void SampleMethod();
    };
}